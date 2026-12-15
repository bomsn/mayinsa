"""The write path: remember / update / forget, on stable items.

Each write is prepared here (scope, hygiene, subject, dedup key, kind rules), judged by
the deterministic merge machine (``merge.py``: Dedup / Supersede / Add, no LLM), and
applied through the store. Every version of an item shares its number (``#42``), so an
agent's reference survives edits. Supersession is timestamp bookkeeping (Zep-style),
never a delete.

Writes never block on curation. A write returns what it did and, for a new item, the
existing items that look like restatements (``similar``), so the calling agent can
merge them; the server only points.

Concurrency: the store's uniqueness guarantees are the source of truth. A read-then-
write race can still collide; the store reports that as retryable and we retry, so a
concurrent writer resolves to deduped/updated instead of surfacing a raw 500.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from .. import identity
from ..config import Settings, get_settings
from ..models import RememberResult, SimilarItem, WriteNote, WriteStatus
from ..store import Store, WriteTx, get_store
from . import board, dedup, hygiene, kinds, merge, refs, taxonomy, trigram
from .errors import Conflict, InvalidInput, MemError, Rejected

logger = logging.getLogger(__name__)

_MAX_RETRIES = 6
_AGENT_CANT_ENFORCE = ("an agent's rule starts as a proposal; only the user puts a rule in "
                       "force (restating it confirms it)")
MAX_BATCH = 25
_SUMMARY_ECHO = 120  # chars of a replaced summary echoed back to the caller


class _Raced(Exception):
    """The row a decision was based on changed before it could be locked: decide again."""


def _caller_actor() -> str | None:
    caller = identity.current()
    return caller.actor if caller else None


def _caller_client() -> str | None:
    caller = identity.current()
    return caller.client if caller else None


def _caller_agent() -> str | None:
    caller = identity.current()
    raw = hygiene.given(caller.agent) if caller else None
    return taxonomy.slugify_agent(raw) if raw is not None else None


class _PendingNicheLookups:
    """Lookups wrapper when a write targets a default department niche that does not exist
    yet: exact-hash and near-dup checks in that uncreated niche are guaranteed empty, while
    external_id and canonical subject lookups still reach existing items in the project."""

    def __init__(self, tx: WriteTx) -> None:
        self._tx = tx

    def live_id_by_hash(self, dedup_hash: bytes, *, exclude_id: str | None = None) -> str | None:
        return None

    def live_id_by_external_id(self, project_id: str, type_id: str, external_id: str) -> str | None:
        return self._tx.live_id_by_external_id(project_id, type_id, external_id)

    def live_id_by_subject(self, type_id: str, subject: str, *,
                           exclude_id: str | None = None) -> str | None:
        return self._tx.live_id_by_subject(type_id, subject, exclude_id=exclude_id)

    def near_dup_candidates(self, project_id: str, type_id: str, niche_id: str | None,
                            content: str, limit: int) -> list[dict]:
        return []


def _echo(row: dict, project: str | None = None) -> str:
    text = row["content"]
    short = text if len(text) <= _SUMMARY_ECHO else text[:_SUMMARY_ECHO - 1] + "…"
    return f"{refs.render(row['item_no'], project)}: {short}"


# What an agent is told when its rule waits for the user: it must not act as if it applied.
_PROPOSED = ("saved as a proposal: not in force until the user restates it (their saying it "
             "confirms it)")


def _notes(*notes: str | WriteNote | None) -> list[WriteNote]:
    return [n if isinstance(n, WriteNote) else WriteNote(text=n) for n in notes if n]


def _rejected(reason: str) -> RememberResult:
    return RememberResult(status=WriteStatus.rejected, reason=reason)


def unkeyed_note(type_row: dict, subject: str | None) -> WriteNote | None:
    """Tell the agent a canonical write landed without a key: it was kept as its own
    entry, and a later correction will only replace it if it carries the key."""
    if type_row["merge_mode"] != "canonical" or subject is not None:
        return None
    keys = list(type_row["subject_keys"] or [])
    how = (" and ".join(f"metadata.{k}" for k in keys) if keys else "subject")
    return WriteNote(code="unkeyed", text=(
        f"saved as its own entry: {type_row['slug']!r} is keyed by {how}, and this write "
        f"had none. Include it so a later correction replaces this entry instead of "
        f"adding another."))


def reason_note(kind: str, status: str | None, body: str | None) -> WriteNote | None:
    """A rule saved without its reason. The reason is what a later session needs to
    apply a rule to a case it doesn't name, or to know when it no longer holds, and it is
    what sessions lose first; nothing blocks the write (no curation), the agent is only
    asked to add the user's reason if they gave one. A retired rule needs none."""
    if kind != "rule" or status == "retired" or body:
        return None
    return WriteNote(code="no_reason", text=(
        "no reason saved: if the user gave one, add it with update(item, project, "
        "body=<the reason>)"))


def _patched(metadata: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """A new version's metadata: the write's keys over the old ones, and a key the write
    sets to null removed (JSON Merge Patch, RFC 7396, one level deep), the way a null
    field removes a score. Without it a key could never be taken away again."""
    merged = {**metadata, **patch}
    return {k: v for k, v in merged.items() if not (k in patch and patch[k] is None)}


def _carried_problem(metadata: dict) -> str | None:
    """A version's merged metadata that no store can keep: only an earlier build (or a
    hand edit) can have stored a NaN or an infinity, which every new version carries over
    unless the write removes it; said in words, with the way to remove it."""
    problem = hygiene.json_problem(metadata)
    if problem:
        return (f"this item's stored metadata {problem}, kept by an earlier build: send that "
                "key as null in metadata to remove it")
    return None


def _meta_too_large(metadata: dict, settings: Settings) -> str | None:
    size = len(json.dumps(metadata).encode("utf-8"))
    if size > settings.metadata_max_bytes:
        return f"metadata too large: {size} bytes > limit {settings.metadata_max_bytes}"
    return None


def _with_retries(store: Store, fn):
    last_exc: Exception | None = None
    for attempt in range(_MAX_RETRIES):
        try:
            return fn()
        except _Raced as e:
            last_exc = e
        except Exception as e:
            if not store.is_retryable(e):
                raise
            last_exc = e
        # brief escalating backoff to break lock-step contention
        time.sleep(0.01 * (attempt + 1))
    assert last_exc is not None
    raise Conflict("The entry kept changing under concurrent writes. No changes were "
                   "saved.") from last_exc


# --------------------------------------------------------------------------- remember


def remember(
    *,
    project: str,
    niche: str | None,
    type: str,
    content: str,
    metadata: dict[str, Any] | None = None,
    subject: str | None = None,
    external_id: str | None = None,
    source: str = "api",
    created_by: str | None = None,
    allow_sensitive: bool = False,
    allow_meta: bool = False,
    create_missing: bool = False,
    body: str | None = None,
    fields: dict[str, Any] | None = None,
    status: str | None = None,
    origin: str | None = None,
    supersedes: str | None = None,
) -> RememberResult:
    """Save one entry. ``content`` is the one-line summary (strictly linted); ``body`` the
    long-form rationale, kept verbatim. ``origin`` says who directed it: 'user' (default)
    or 'agent' for something the agent inferred on its own; an agent's rule waits as
    'proposed'. ``supersedes`` names an item (#n or id) this write is the new version of.
    """
    settings = get_settings()
    store = get_store()
    niche, subject, external_id, status, origin, supersedes = (
        hygiene.given(v) for v in (niche, subject, external_id, status, origin, supersedes))
    metadata = metadata or {}
    problem = hygiene.json_problem([metadata, fields, subject, external_id, supersedes])
    if problem:
        return _rejected(f"metadata, fields, subject or external_id {problem}")
    metadata = hygiene.as_stored(metadata)  # its key and dedup basis are what is stored
    created_by = created_by or _caller_actor()
    too_large = _meta_too_large(metadata, settings)
    if too_large:
        return _rejected(too_large)
    try:
        origin = kinds.check_origin(origin)
    except Rejected as e:
        return _rejected(e.reason)

    res = _with_retries(store, lambda: _remember_once(
        store=store, settings=settings, project=project, niche=niche, type=type,
        content=content, metadata=metadata, subject=subject, external_id=external_id,
        source=source, created_by=created_by, allow_sensitive=allow_sensitive,
        allow_meta=allow_meta, create_missing=create_missing, body=body, fields=fields,
        status=status, origin=origin, supersedes=supersedes,
    ))
    board.renew_caller_leases()
    return res


def _remember_once(
    *,
    store: Store,
    settings: Settings,
    project: str,
    niche: str | None,
    type: str,
    content: str,
    metadata: dict[str, Any],
    subject: str | None,
    external_id: str | None,
    source: str,
    created_by: str | None,
    allow_sensitive: bool,
    allow_meta: bool,
    create_missing: bool,
    body: str | None,
    fields: dict[str, Any] | None,
    status: str | None,
    origin: str,
    supersedes: str | None,
) -> RememberResult:
    with store.write() as tx:
        # Resolve scope. Typo guard: unless create_missing, a non-existent project, niche
        # or type is an error (a typo must NOT silently mint a new on_query/log type whose
        # memories never surface as pinned, nor a niche no context() call will look in).
        if create_missing:
            proj = taxonomy.ensure_project_row(tx, project)
        else:
            proj = taxonomy.require_project_row(tx, project)
        pending_default: str | None = None
        if not niche:
            default = taxonomy.caller_default_niche(proj["slug"])
            if default:
                niche_row = tx.niche(proj["id"], default)
                if niche_row is None:
                    # Defer creating the default department until we actually add a new
                    # item into it (never leave orphan niches after a rejected write or a
                    # keyed correction that stays at a wider scope).
                    pending_default = default
            else:
                niche_row = None
        elif niche.strip() == taxonomy.PROJECT_WIDE:
            niche_row = None
        elif create_missing:
            niche_row = taxonomy.ensure_niche_row(tx, proj["id"], niche)
        else:
            niche_row = taxonomy.require_niche_row(tx, proj["id"], niche)
        niche_id = niche_row["id"] if niche_row else None
        if create_missing:
            type_row = taxonomy.ensure_type_named(tx, proj, type)
        else:
            type_row = taxonomy.require_type_row(tx, proj["id"], type)
        if type_row["archived_at"] is not None:
            # no read lists or surfaces an archived type's entries unless it is named, so
            # a write there would be saved where nobody looks
            raise InvalidInput(f"type {type_row['slug']!r} is archived: its entries are no "
                               "longer surfaced or listed. Save it under another type.")
        kind = type_row["kind"]

        clean = hygiene.normalize(content)
        try:
            hygiene.lint(clean, char_limit=type_row["char_limit"],
                         max_chars=settings.content_max_chars,
                         allow_sensitive=allow_sensitive, allow_meta=allow_meta)
            clean_body = hygiene.clean_body(body, max_chars=settings.body_max_chars,
                                            allow_sensitive=allow_sensitive)
            status = kinds.check_status(kind, type_row["slug"], status)
            new_fields = kinds.check_fields(fields, type_row["content_schema"])
        except Rejected as e:
            return _rejected(e.reason)

        subj = dedup.derive_subject(
            list(type_row["subject_keys"] or []), metadata, type_row["merge_mode"], subject
        )
        basis, is_keyed = dedup.derive_dedup_basis(type_row["content_schema"], metadata, clean)
        d_hash = dedup.compute_dedup_hash(proj["id"], type_row["id"], niche_id, basis)
        version = dict(project_id=proj["id"], niche_id=niche_id, type_id=type_row["id"],
                       subject=subj, content=clean, metadata=metadata, dedup_hash=d_hash,
                       external_id=external_id, source=source, created_by=created_by,
                       origin=origin, client=_caller_client(), agent=_caller_agent())

        followed_to = None
        confirmed = False
        if supersedes is not None:
            target = refs.resolve(tx, supersedes, project_id=proj["id"], lock=True)
            if target.head["project_id"] != proj["id"]:
                return _rejected(f"{target.label(target.item_no)} is in another project; "
                                 "supersedes must name an item in this project")
            if target.head["type_id"] != type_row["id"]:
                return _rejected(f"{refs.render(target.item_no)} is not a {type_row['slug']!r}; "
                                 "supersedes must name an item of the same type")
            followed_to = target.followed_to
            old = target.head
            same_fact = False
        else:
            action = merge.decide(
                merge.Write(project_id=proj["id"], type_id=type_row["id"],
                            merge_mode=type_row["merge_mode"], niche_id=niche_id,
                            content=clean, subject=subj, dedup_hash=d_hash,
                            is_keyed=is_keyed, external_id=external_id,
                            scope=dedup.key_scope(type_row["content_schema"], metadata)),
                _PendingNicheLookups(tx) if pending_default else tx,
                neardup_threshold=settings.neardup_threshold,
            )
            if isinstance(action, merge.Add):
                if kind == "rule" and origin == "agent" and status not in (None, "proposed"):
                    return _rejected(_AGENT_CANT_ENFORCE)
                if pending_default is not None:
                    niche_row = taxonomy.ensure_niche_row(tx, proj["id"], pending_default)
                    niche_id = niche_row["id"]
                    version["niche_id"] = niche_id
                    version["dedup_hash"] = dedup.compute_dedup_hash(
                        proj["id"], type_row["id"], niche_id, basis)
                return _add(tx, settings, type_row, version, kind=kind, status=status,
                            body=clean_body, fields=new_fields, is_keyed=is_keyed,
                            notes=_notes(unkeyed_note(type_row, subj)))
            old_id = action.id if isinstance(action, merge.Dedup) else action.old_id
            old = tx.lock_live(old_id)
            if not old:
                raise _Raced(old_id)
            same_fact = isinstance(action, merge.Dedup)
            if (same_fact and kind == "rule" and status is None and origin != "agent"
                    and old["status"] == "proposed"):
                status = "active"  # the user restating an agent's proposal confirms it
                confirmed = True
                in_force = _proposed_against(tx, old)
                if in_force:
                    return _confirm_proposal(tx, settings, type_row, old, in_force,
                                             content=clean, body=clean_body,
                                             metadata=metadata, fields=new_fields,
                                             version=version)
            # A match on the key or on normalized text is the same entry, but if its wording
            # changed (a new outcome, a flipped sign) the new text is kept as a new version.
            reworded = clean != old["content"] and (
                is_keyed or not merge.same_figures(old["content"], clean))
            if same_fact and not reworded and not _adds_information(
                    old, metadata, clean_body, new_fields, status):
                tx.bump_salience(old["id"])
                return RememberResult(status=WriteStatus.deduped, id=old["id"],
                                      item=refs.render(old["item_no"]))

        # A rule the agent inferred never changes one the user set, and only the user
        # puts a rule in force. Restating a user's rule with more detail is fine (the rule
        # itself is unchanged); a different rule for the same key waits beside it as a
        # proposal, so nothing in force changes without the user. Its reason (the body,
        # shown as +why) is part of the rule: an agent's theory of why must never read as
        # the user's.
        if kind == "rule" and origin == "agent" and status == "active" and old["status"] != "active":
            return _rejected(_AGENT_CANT_ENFORCE)
        if (kind == "rule" and origin == "agent" and old["status"] in ("active", "retired")
                and old["origin"] != "agent"):
            if old["status"] == "retired" and (same_fact or supersedes is not None):
                return _rejected(f"{refs.render(old['item_no'])} is a rule the user retired; an "
                                 "agent can't change or reopen it on its own. Ask the user, "
                                 "then update it.")
            if not same_fact:
                # Keep the proposal in the scope of the rule it is proposed against so
                # project-wide packs surface it and confirming it there finds it.
                prop_niche = old["niche_id"]
                prop_hash = dedup.compute_dedup_hash(
                    proj["id"], type_row["id"], prop_niche, basis)
                existing_id = tx.live_id_by_hash(prop_hash)
                if existing_id:
                    existing = tx.lock_live(existing_id)
                    if not existing:
                        raise _Raced(existing_id)
                    if not _adds_information(existing, metadata, clean_body, new_fields, None):
                        tx.bump_salience(existing["id"])
                        return RememberResult(status=WriteStatus.deduped, id=existing["id"],
                                              item=refs.render(existing["item_no"]))
                    if existing["status"] == "proposed":
                        merged_prop_meta = _patched(existing["metadata"], metadata)
                        too_large = (_meta_too_large(merged_prop_meta, settings)
                                     or _carried_problem(merged_prop_meta))
                        if too_large:
                            return _rejected(too_large)
                        prop_basis, _ = dedup.derive_dedup_basis(
                            type_row["content_schema"], merged_prop_meta, clean)
                        prop_version = {
                            **version,
                            "niche_id": existing["niche_id"],
                            "subject": existing["subject"],
                            "metadata": merged_prop_meta,
                            "external_id": external_id or existing["external_id"],
                            "dedup_hash": dedup.compute_dedup_hash(
                                proj["id"], type_row["id"], existing["niche_id"], prop_basis),
                            "body": clean_body if clean_body is not None else existing["body"],
                            "fields": kinds.merge_fields(existing["fields"], new_fields),
                            "status": existing["status"],
                        }
                        clash = _identity_clash(tx, existing, prop_version)
                        if clash:
                            return _rejected(clash)
                        new_prop = tx.supersede(existing["id"], **prop_version)
                        return RememberResult(
                            status=WriteStatus.updated, id=new_prop["id"],
                            item=refs.render(new_prop["item_no"]),
                            superseded_id=existing["id"],
                            notes=_notes(_PROPOSED, reason_note(kind, prop_version["status"],
                                                                prop_version["body"])))
                    if existing["status"] == "retired" and existing["origin"] != "agent":
                        return _rejected(f"{refs.render(existing['item_no'])} is a rule the user "
                                         "retired; an agent can't change or reopen it on its own. "
                                         "Ask the user, then update it.")
                    if existing["status"] == "active" and existing["origin"] != "agent":
                        return _rejected(f"{refs.render(existing['item_no'])} is a rule the user "
                                         "set; an agent can't change it on its own. Ask the user, "
                                         "then update it.")
                    return _rejected(f"identical entry {refs.render(existing['item_no'])} is "
                                     "already live; update or merge that one instead")
                beside_note = (
                    f"kept as a proposal beside {refs.render(old['item_no'])}, which the user "
                    "set; that rule stays in force until the user confirms the change"
                    if old["status"] == "active" else
                    f"kept as a separate proposal; {refs.render(old['item_no'])} stays retired"
                )
                return _add(tx, settings, type_row,
                            {**version, "niche_id": prop_niche, "dedup_hash": prop_hash,
                             "subject": None, "external_id": None}, kind=kind,
                            status=None, body=clean_body, fields=new_fields,
                            is_keyed=is_keyed, relates_to=old["item_no"],
                            notes=_notes(beside_note))
            denied = None
            if status is not None and status != old["status"]:
                denied = "change its status"
            elif subj is not None and subj != old["subject"]:
                denied = "re-key it"
            elif clean_body is not None and clean_body != old["body"]:
                denied = "change its reason (the body)"
            if denied:
                return _rejected(f"{refs.render(old['item_no'])} is a rule the user set; an "
                                 f"agent can't {denied} on its own. Ask the user, then update it.")

        # A new version of an existing item: everything the write leaves unsaid carries
        # over (metadata merges, a null removing a key; the canonical key stays unless
        # the write names a new one),
        # so adding a body never strips the key a later correction needs to find it.
        if kind == "rule" and status is None and origin != "agent":
            status = "active"  # a user restating a rule puts it in force
        if same_fact and origin == "agent":
            version["origin"] = old["origin"]  # adding detail doesn't change who set it
        merged_meta = _patched(old["metadata"], metadata)
        too_large = _meta_too_large(merged_meta, settings) or _carried_problem(merged_meta)
        if too_large:
            return _rejected(too_large)
        # The key changes only when this write names one (explicitly or through every key
        # field); re-deriving from merged metadata would re-key an explicit subject.
        new_subject = subj or old["subject"]

        # A correction keeps the entry's reach: written from a narrower area it stays at
        # the wider scope it already had (moving a project-wide rule into one niche would
        # hide it from every other pack); narrowing takes an explicit update(niche=...).
        old_path = tx.hydrate([old["id"]])[old["id"]]["niche"]
        new_path = niche_row["slug"] if niche_row else pending_default
        kept_path = _wider_scope(old_path, new_path)
        if kept_path == new_path:
            if pending_default is not None:
                niche_row = taxonomy.ensure_niche_row(tx, proj["id"], pending_default)
                niche_id = niche_row["id"]
            kept_niche_id = niche_id
        else:
            kept_niche_id = old["niche_id"]
        basis, _ = dedup.derive_dedup_basis(type_row["content_schema"], merged_meta, clean)
        version.update(
            niche_id=kept_niche_id, subject=new_subject, metadata=merged_meta,
            external_id=external_id or old["external_id"],
            dedup_hash=dedup.compute_dedup_hash(proj["id"], type_row["id"], kept_niche_id, basis),
            body=clean_body if clean_body is not None else old["body"],
            fields=kinds.merge_fields(old["fields"], new_fields),
            status=status if status is not None else old["status"],
        )
        # If the user restates an agent's proposal from inside a narrower department (so
        # initial hash lookup missed the wider-scoped proposal and matched the rule by
        # key), confirm that proposal instead of rejecting as a duplicate of it.
        if kind == "rule" and origin != "agent" and old["status"] in ("active", "retired"):
            cand_id = tx.live_id_by_hash(version["dedup_hash"], exclude_id=old["id"])
            if cand_id:
                cand = tx.lock_live(cand_id)
                if cand and cand["status"] == "proposed":
                    in_force = _proposed_against(tx, cand)
                    if in_force and in_force["id"] == old["id"]:
                        return _confirm_proposal(tx, settings, type_row, cand, old,
                                                 content=clean, body=clean_body,
                                                 metadata=metadata, fields=new_fields,
                                                 version=version)
        clash = _identity_clash(tx, old, version)
        if clash:
            return _rejected(clash)
        notes = []
        if confirmed:
            notes.append(f"confirmed: {refs.render(old['item_no'])} is now in force")
        elif kind == "rule" and version["status"] == "proposed":
            notes.append(_PROPOSED)
        if kept_path != new_path:
            notes.append(f"kept in {_scope_name(kept_path)}, the wider scope it already had; "
                         f"to narrow it, update it with niche={new_path!r}")
        notes.append(reason_note(kind, version["status"], version["body"]))
        new = tx.supersede(old["id"], **version)
        _audit_decline(tx, kind, old, version["status"], version["origin"], new, created_by)
        return RememberResult(
            status=WriteStatus.updated, id=new["id"], item=refs.render(new["item_no"]),
            superseded_id=old["id"],
            replaced=_echo(old) if version["content"] != old["content"] else None,
            moved_from_niche=_scope_name(old_path) if kept_path != old_path else None,
            followed_to=followed_to, notes=_notes(*notes))


def _scope_name(path: str | None) -> str:
    return path or "(project-wide)"


def _wider_scope(old_path: str | None, new_path: str | None) -> str | None:
    """The scope a new version of an existing entry keeps: the wider of the two when one
    contains the other, else where it already was (moving sideways needs an update)."""
    if old_path is None or new_path is None:
        return None
    if old_path == new_path or old_path in taxonomy.ancestor_paths(new_path):
        return old_path
    if new_path in taxonomy.ancestor_paths(old_path):
        return new_path
    return old_path


def _adds_information(old: dict, metadata: dict[str, Any], body: str | None,
                      fields: dict[str, Any], status: str | None) -> bool:
    """A duplicate write that carries new metadata, a new body, scores or status is a new
    version of the same item, not a no-op: dropping it would lose what the caller added."""
    return ((bool(metadata) and _patched(old["metadata"], metadata) != old["metadata"])
            or (body is not None and body != old["body"])
            or (bool(fields) and kinds.merge_fields(old["fields"], fields) != old["fields"])
            or (status is not None and status != old["status"]))


def _identity_clash(tx: WriteTx, head: dict, version: dict, *,
                    also_replacing: str | None = None) -> str | None:
    """A new version of ``head`` may not take the exact text, canonical key or external
    id another live item holds (``also_replacing`` is a row this write retires too)."""
    mine = {head["id"], also_replacing}
    other = tx.live_id_by_hash(version["dedup_hash"], exclude_id=head["id"])
    if other and other not in mine:
        return (f"identical entry {_ref_of(tx, other)} is already live; forget or merge one "
                "of them instead of making both say the same thing")
    if version["subject"] is not None:
        taken = tx.live_id_by_subject(version["type_id"], version["subject"],
                                      exclude_id=head["id"])
        if taken and taken not in mine:
            return f"{_ref_of(tx, taken)} already holds the key {version['subject']!r}"
    if version["external_id"] is not None:
        holder = tx.live_id_by_external_id(version["project_id"], version["type_id"],
                                           version["external_id"])
        if holder and holder not in mine:
            return f"{_ref_of(tx, holder)} already holds external id {version['external_id']!r}"
    return None


def _proposed_against(tx: WriteTx, proposal: dict) -> dict | None:
    """The rule an agent's proposal was kept beside (active or retired, still holding its
    key/scope), if it still lives."""
    target = tx.link_target(proposal["project_id"], proposal["item_no"], "relates")
    if target is None:
        return None
    rule = tx.lock_item_head(proposal["project_id"], target)
    if rule and rule["type_id"] == proposal["type_id"] and rule["status"] in ("active", "retired"):
        return rule
    return None


def _confirm_proposal(tx: WriteTx, settings: Settings, type_row: dict, proposal: dict,
                      rule: dict, *, content: str, body: str | None, metadata: dict[str, Any],
                      fields: dict[str, Any], version: dict) -> RememberResult:
    """The user restating an agent's proposal that sits beside a rule they set means
    "this replaces my rule". The rule keeps its number, key and scope and takes the
    proposal's wording; the proposal is merged into it. Never two contradictory rules
    in force, and never a key collision."""
    merged_meta = _patched({**rule["metadata"], **proposal["metadata"]}, metadata)
    too_large = _meta_too_large(merged_meta, settings)
    if too_large:
        return _rejected(too_large)
    basis, _ = dedup.derive_dedup_basis(type_row["content_schema"], merged_meta, content)
    new_version = dict(
        project_id=rule["project_id"], niche_id=rule["niche_id"], type_id=rule["type_id"],
        subject=rule["subject"], content=content, metadata=merged_meta,
        dedup_hash=dedup.compute_dedup_hash(rule["project_id"], rule["type_id"],
                                            rule["niche_id"], basis),
        external_id=rule["external_id"], source=version["source"],
        created_by=version["created_by"], client=version["client"], agent=version["agent"],
        origin="user", status="active",
        body=body if body is not None else (proposal["body"] or rule["body"]),
        fields=kinds.merge_fields(kinds.merge_fields(rule["fields"], proposal["fields"]), fields),
    )
    clash = _identity_clash(tx, rule, new_version, also_replacing=proposal["id"])
    if clash:
        return _rejected(clash)
    tx.soft_forget(proposal["id"])
    _merge_link(tx, rule["project_id"], proposal["item_no"], rule["item_no"],
                version["created_by"])
    new = tx.supersede(rule["id"], **new_version)
    return RememberResult(
        status=WriteStatus.updated, id=new["id"], item=refs.render(rule["item_no"]),
        superseded_id=rule["id"], replaced=_echo(rule),
        notes=_notes(f"{refs.render(proposal['item_no'])} confirmed: it replaces "
                     f"{refs.render(rule['item_no'])}, which keeps its number",
                     reason_note("rule", "active", new_version["body"])))


def _audit_decline(tx: WriteTx, kind: str, old: dict, new_status: str | None,
                   new_origin: str | None, new: dict, actor: str | None) -> None:
    """Record a user declining a proposed rule in the append-only audit trail across every
    write path (an agent withdrawing its own proposal is not a user decline)."""
    if (kind == "rule" and old["status"] == "proposed" and new_status == "retired"
            and new_origin != "agent"):
        tx.audit(new["id"], "decline_proposal", actor,
                 {"project_id": old["project_id"], "item_no": old["item_no"],
                  "previous_id": old["id"]})


def _ref_of(tx: WriteTx, memory_id: str, project: str | None = None) -> str:
    """The item a version belongs to, named in the caller's frame (``project`` qualifies
    it when the caller named the edited item as ``project#n``)."""
    v = tx.version(memory_id)
    return refs.render(v["item_no"], project) if v else memory_id


def _add(tx: WriteTx, settings: Settings, type_row: dict, version: dict, *, kind: str,
         status: str | None, body: str | None, fields: dict[str, Any], is_keyed: bool,
         notes: list[WriteNote], relates_to: int | None = None) -> RememberResult:
    """Insert a new item and point at existing items that restate it."""
    caller = identity.current()
    if caller and caller.user_id and settings.quota_max_memories > 0:
        tx.lock_tenant_quota(caller.user_id)
        if tx.count_live_memories() >= settings.quota_max_memories:
            raise InvalidInput(
                f"workspace memory limit reached ({settings.quota_max_memories} live memories); "
                "archive older memories to make room"
            )
    status = status or kinds.default_status(kind, version["origin"])
    if kind == "rule" and status == "proposed":
        notes = _notes(_PROPOSED, *notes)
    notes = _notes(*notes, reason_note(kind, status, body))
    new = tx.insert_memory(**version, body=body, fields=kinds.merge_fields({}, fields),
                           status=status)
    if relates_to is not None:
        tx.add_link(version["project_id"], new["item_no"], relates_to, "relates",
                    version["created_by"])
    similar: list[SimilarItem] = []
    if kind in ("rule", "item", "note"):
        # Above the auto-dedup threshold a log write in the same niche with the same
        # figures would have been deduped (similar_items still lists the rest); canonical
        # and keyed types never near-dedup, so every close restatement is a candidate.
        ceiling = (settings.neardup_threshold
                   if type_row["merge_mode"] == "log" and not is_keyed else 1.01)
        for cand, score in merge.similar_items(
                tx.similar_candidates(version["project_id"], version["type_id"],
                                      version["content"], merge.NEAR_DUP_CANDIDATES),
                version["content"], floor=settings.similar_threshold, ceiling=ceiling,
                exclude_item=new["item_no"], niche_id=version["niche_id"]):
            tx.add_link(version["project_id"], new["item_no"], cand["item_no"], "possible_dup",
                        version["created_by"])
            similar.append(SimilarItem(item=refs.render(cand["item_no"]), summary=cand["content"],
                                       origin=cand["origin"], saved_at=cand["saved_at"],
                                       client=cand["client"], agent=cand["agent"],
                                       similarity=round(score, 4)))
    return RememberResult(status=WriteStatus.stored, id=new["id"],
                          item=refs.render(new["item_no"]), similar=similar, notes=notes)


# What one entry of a batch may say about itself. Everything else (who wrote it, through
# which interface, the lint overrides) is the call's, so an entry can never claim
# another author or source.
ENTRY_FIELDS = ("type", "content", "niche", "metadata", "subject", "external_id", "body",
                "fields", "status", "origin", "supersedes")


def remember_many(project: str, entries: list[dict[str, Any]], **common: Any) -> list[RememberResult]:
    """Save up to ``MAX_BATCH`` entries, each in its own transaction, each with its own
    result: one bad entry (a typo'd niche, a lint rejection) never sinks the others."""
    if not entries:
        raise InvalidInput("entries is empty")
    if len(entries) > MAX_BATCH:
        raise InvalidInput(f"at most {MAX_BATCH} entries per call, got {len(entries)}")
    results = []
    for entry in entries:
        unknown = sorted(set(entry) - set(ENTRY_FIELDS))
        if unknown:
            results.append(_rejected(f"unknown entry field(s) {', '.join(map(repr, unknown))}; "
                                     f"an entry may set: {', '.join(ENTRY_FIELDS)}"))
            continue
        if not entry.get("type") or not entry.get("content"):
            results.append(_rejected("an entry needs a type and content"))
            continue
        try:
            results.append(remember(project=project, **{"niche": None, **common, **entry}))
        except MemError as e:
            results.append(_rejected(getattr(e, "reason", None) or str(e)))
        except Exception as e:  # noqa: BLE001 - one entry's failure must not sink the batch
            logger.exception("batch entry failed")
            results.append(_rejected(f"not saved: the server failed on this entry "
                                     f"({type(e).__name__}); the other entries are unaffected"))
    return results


# --------------------------------------------------------------------------- update


def update(
    item: str,
    *,
    project: str | None = None,
    content: str | None = None,
    body: str | None = None,
    metadata: dict[str, Any] | None = None,
    fields: dict[str, Any] | None = None,
    status: str | None = None,
    niche: str | None = None,
    merged_into: str | None = None,
    origin: str | None = None,
    subject: str | None = None,
    create_missing: bool = False,
    allow_sensitive: bool = False,
    allow_meta: bool = False,
    source: str | None = None,
    actor: str | None = None,
) -> RememberResult:
    """Write a new version of an item (``#n`` with ``project``, or any version id).

    Unspecified attributes carry over; ``body=""`` clears the body, and a ``None`` field
    or metadata value removes that field or key. ``niche`` moves the item. ``merged_into`` retires it into
    another item: references to it then resolve there. ``subject`` gives the item the
    key a later write with the same key replaces (types that keep one current value
    only), or changes it.

    ``source`` names the interface making the edit; omitted, the version keeps the
    previous one. The version is attributed to whoever made the edit: ``actor`` (an
    interface with its own sign-in, like the dashboard), else the authenticated caller,
    else the prior author. ``origin`` likewise defaults to the prior version's.
    """
    settings = get_settings()
    store = get_store()
    # body is not normalized: on an edit, body="" deliberately clears it. A subject sent
    # empty is "not given" (some clients fill every field with ""): a key can be changed
    # but never removed by accident, since an unkeyed rule can't be corrected by key.
    niche, status, origin, merged_into, subject = (
        hygiene.given(v) for v in (niche, status, origin, merged_into, subject))
    problem = hygiene.json_problem([metadata, fields, niche, merged_into, subject])
    if problem:
        return _rejected(f"metadata, fields, niche, merged_into or subject {problem}")
    if metadata is not None:
        metadata = hygiene.as_stored(metadata)
    if origin is not None:
        try:
            origin = kinds.check_origin(origin)
        except Rejected as e:
            return _rejected(e.reason)
    try:
        res = _update_once(store, settings, item, project=project, content=content, body=body,
                           metadata=metadata, fields=fields, status=status, niche=niche,
                           merged_into=merged_into, origin=origin, subject=subject,
                           create_missing=create_missing, allow_sensitive=allow_sensitive,
                           allow_meta=allow_meta, source=source, actor=actor)
    except Exception as e:
        # The row is locked, so only a concurrent write elsewhere (e.g. another live
        # row taking the same subject between our check and insert) lands here. It is
        # not retried: the caller's edit was decided against state that changed.
        if store.is_retryable(e):
            raise Conflict("A matching entry was saved concurrently. No changes were saved.") from e
        raise
    board.renew_caller_leases()
    return res


def _update_once(store: Store, settings: Settings, item: str, *, project: str | None,
                 content: str | None, body: str | None, metadata: dict[str, Any] | None,
                 fields: dict[str, Any] | None, status: str | None, niche: str | None,
                 merged_into: str | None, origin: str | None, subject: str | None,
                 create_missing: bool, allow_sensitive: bool, allow_meta: bool,
                 source: str | None, actor: str | None) -> RememberResult:
    with store.write() as tx:
        project_id = taxonomy.require_project_row(tx, project)["id"] if project else None
        target = refs.resolve(tx, item, project_id=project_id, lock=True,
                              follow_merges=merged_into is None)
        old = target.head
        editor = actor or _caller_actor() or old["created_by"]

        trow = tx.type_by_id(old["type_id"])
        kind = trow["kind"]
        if merged_into is not None:
            if any(v is not None for v in (content, body, metadata, fields, status, niche,
                                           subject)):
                raise InvalidInput("merged_into retires the item; send other changes separately")
            if (kind == "rule" and origin == "agent" and old["status"] in ("active", "retired")
                    and old["origin"] != "agent"):
                verb = "retired" if old["status"] == "retired" else "set"
                return _rejected(f"{target.label(old['item_no'])} is a rule the user {verb}; an "
                                 "agent can't merge it away on its own. Ask the user, then "
                                 "update it.")
            return _merge(tx, target, merged_into, editor,
                          frame_id=project_id or old["project_id"])
        new_content = old["content"] if content is None else hygiene.normalize(content)
        new_meta = old["metadata"] if metadata is None else _patched(old["metadata"], metadata)
        too_large = _meta_too_large(new_meta, settings) or _carried_problem(new_meta)
        if too_large:
            return _rejected(too_large)
        try:
            hygiene.lint(new_content, char_limit=trow["char_limit"],
                         max_chars=settings.content_max_chars,
                         allow_sensitive=allow_sensitive, allow_meta=allow_meta)
            new_body = (old["body"] if body is None else
                        hygiene.clean_body(body, max_chars=settings.body_max_chars,
                                           allow_sensitive=allow_sensitive))
            new_status = kinds.check_status(kind, trow["slug"], status) or old["status"]
            given_fields = kinds.check_fields(fields, trow["content_schema"])
            new_fields = kinds.merge_fields(old["fields"], given_fields)
        except Rejected as e:
            return _rejected(e.reason)

        niche_id = old["niche_id"]
        if niche is not None:
            path = niche.strip()
            if path == taxonomy.PROJECT_WIDE:  # "" can't say it: clients send "" for "not given"
                niche_id = None
            elif create_missing:
                niche_id = taxonomy.ensure_niche_row(tx, old["project_id"], path)["id"]
            else:
                niche_id = taxonomy.require_niche_row(tx, old["project_id"], path)["id"]

        # The key a later write with the same key replaces. An explicit subject is the
        # caller's choice. Otherwise a key that came from the type's key metadata follows
        # that metadata: a stale key would let a later write for the new key create a
        # second live value instead of superseding this one. A subject given explicitly at
        # write time is the caller's choice and never re-derived.
        new_subject = old["subject"]
        if (subject is not None and kind == "rule" and old["status"] == "proposed"
                and new_status == "active" and _proposed_against(tx, old)):
            # putting the proposal in force replaces the rule it was proposed against,
            # and the proposal takes over that rule's key
            raise InvalidInput(f"putting {target.label(old['item_no'])} in force replaces the "
                               "rule it was proposed against and takes its key; change the key "
                               "in a separate update. No changes were saved.")
        if subject is not None:
            if trow["merge_mode"] != "canonical":
                raise InvalidInput(f"type {trow['slug']!r} keeps no key: each of its entries "
                                   "stands on its own. No changes were saved.")
            new_subject = dedup.derive_subject([], {}, "canonical", subject)
        elif metadata is not None and trow["merge_mode"] == "canonical" and trow["subject_keys"]:
            keys = list(trow["subject_keys"])
            key_derived = (dedup.derive_subject(keys, old["metadata"], "canonical", None)
                           == old["subject"])
            derived = dedup.derive_subject(keys, new_meta, "canonical", None)
            if key_derived and derived is not None:
                new_subject = derived
        if new_subject is not None and new_subject != old["subject"]:
            taken = tx.live_id_by_subject(old["type_id"], new_subject, exclude_id=old["id"])
            if taken:
                raise InvalidInput(
                    f"{_ref_of(tx, taken, target.project)} already holds subject "
                    f"{new_subject!r}; update or forget that one instead. No changes were saved.")

        if (new_content, new_body, new_meta, new_fields, new_status, niche_id, new_subject) == (
                old["content"], old["body"], old["metadata"], old["fields"], old["status"],
                old["niche_id"], old["subject"]):
            return RememberResult(status=WriteStatus.deduped, id=old["id"],
                                  item=target.label(old["item_no"]), followed_to=target.followed_to,
                                  notes=_notes("nothing changed; no new version was written"))

        basis, _ = dedup.derive_dedup_basis(trow["content_schema"], new_meta, new_content)
        d_hash = dedup.compute_dedup_hash(old["project_id"], old["type_id"], niche_id, basis)
        other = tx.live_id_by_hash(d_hash, exclude_id=old["id"])
        if other:
            raise InvalidInput(f"Another active memory ({_ref_of(tx, other, target.project)}) "
                               "already contains this entry. No changes were saved.")

        # The same guard as remember: only the user puts a rule in force, and an agent
        # never changes or reopens a rule the user set or retired.
        if kind == "rule" and origin == "agent":
            if new_status == "active" and old["status"] != "active":
                return _rejected(_AGENT_CANT_ENFORCE)
            if old["status"] == "retired" and old["origin"] != "agent":
                return _rejected(f"{target.label(old['item_no'])} is a rule the user retired; "
                                 "an agent can't change or reopen it on its own. Ask the "
                                 "user, then update it.")
            if (old["status"] == "active" and old["origin"] != "agent"
                    and (new_content, new_body, new_status, niche_id, new_subject)
                    != (old["content"], old["body"], old["status"], old["niche_id"],
                        old["subject"])):
                return _rejected(f"{target.label(old['item_no'])} is a rule the user set; an "
                                 "agent can't change it on its own. Propose the change with "
                                 "remember(origin='agent'), or ask the user.")

        # The user putting a proposal in force means what restating it means: when it was
        # proposed against a rule they set, it replaces that rule (never two contradictory
        # rules in force side by side).
        if kind == "rule" and old["status"] == "proposed" and new_status == "active":
            in_force = _proposed_against(tx, old)
            if in_force:
                return _confirm_proposal(
                    tx, settings, trow, old, in_force, content=new_content,
                    body=new_body if body is not None else None, metadata=metadata or {},
                    fields=given_fields,
                    version={"source": source or old["source"], "created_by": editor,
                             "client": _caller_client(), "agent": _caller_agent()})

        in_force_now = kind == "rule" and new_status == "active" and old["status"] != "active"
        retired_by_user = (kind == "rule" and new_status == "retired"
                           and old["status"] != "retired" and origin != "agent")
        new_origin = "user" if origin == "user" or in_force_now or retired_by_user else old["origin"]
        new = tx.supersede(
            old["id"], project_id=old["project_id"], niche_id=niche_id, type_id=old["type_id"],
            subject=new_subject, content=new_content, metadata=new_meta, dedup_hash=d_hash,
            external_id=old["external_id"], source=source or old["source"], created_by=editor,
            body=new_body, fields=new_fields, status=new_status,
            # the user editing confirms it as theirs, and putting a rule in force or
            # retiring/declining one (unless origin='agent') is the user's act
            origin=new_origin,
            # who wrote this version; unknown is unknown, never the previous writer
            client=_caller_client(), agent=_caller_agent(),
        )
        _audit_decline(tx, kind, old, new_status, new_origin, new, editor)
        if kind == "item" and new_status in board.FINISHED_STAGES and old["status"] != new_status:
            board.sync_item_finished(
                tx, old["project_id"], old["item_no"], new["id"], new_status,
                actor=editor,
            )
        # The missing reason matters when the rule says something anew or is put in
        # force; moving, re-keying or re-scoring it says nothing the reason would explain.
        said_anew = (new_content, new_body) != (old["content"], old["body"]) or in_force_now
        return RememberResult(status=WriteStatus.updated, id=new["id"],
                              item=target.label(new["item_no"]), superseded_id=old["id"],
                              followed_to=target.followed_to,
                              notes=_notes(reason_note(kind, new_status, new_body)
                                           if said_anew else None))


def _merge_link(tx: WriteTx, project_id: str, source: int, target: int,
                editor: str | None) -> None:
    """Record that ``source`` lives on in ``target``. Whatever was merged into the source
    belongs to the target from now on: a merge always points straight at the final item,
    so history and forgetting reach every merged item in one hop. Every path that merges
    (a merge, a confirmed proposal) goes through here."""
    tx.add_link(project_id, source, target, "merged_into", editor)
    tx.repoint_merges(project_id, source, target)
    tx.delete_board(project_id, [source], include_trail=False)
    tx.repoint_board_blocker(project_id, source, target)
    tx.repoint_item_notes(project_id, source, target)


def _merge(tx: WriteTx, source: refs.Resolved, into: str, editor: str | None, *,
           frame_id: str) -> RememberResult:
    """Retire ``source`` into another live item; its references resolve there from now on.

    ``into`` is read in the caller's frame (``frame_id``): an unqualified ``#n`` is the
    caller's project's item even when the source was named as ``global#n``."""
    head = source.head
    target = refs.resolve(tx, into, project_id=frame_id, lock=True)
    if target.head["project_id"] != head["project_id"]:
        raise InvalidInput(f"{source.label(source.item_no)} and {target.label(target.item_no)} "
                           "are in different projects; only items of one project merge")
    if target.item_no == source.item_no:
        raise InvalidInput(f"{source.label(source.item_no)} can't be merged into itself")
    board.guard_item_removal(tx, head["project_id"], source.item_no, head["id"],
                             for_action="merge", actor=editor)
    tx.soft_forget(head["id"])
    _merge_link(tx, head["project_id"], source.item_no, target.item_no, editor)
    tx.audit(head["id"], "merge", editor, {"item_no": source.item_no, "into": target.item_no})
    src, dst = source.label(source.item_no), source.label(target.item_no)
    return RememberResult(status=WriteStatus.updated, id=target.head["id"],
                          item=dst, superseded_id=head["id"],
                          followed_to=dst if target.followed_to else None,
                          notes=_notes(f"{src} merged into {dst}: references to {src} now "
                                       f"lead to {dst}, and its text stays in {dst}'s history"))


# --------------------------------------------------------------------------- forget


def _purge(tx: WriteTx, project_id: str, item_no: int, actor: str | None,
           why: dict[str, Any] | None = None) -> int:
    """Hard-delete every version of an item, each audited (append-only) first."""
    ids = tx.item_version_ids(project_id, item_no)
    for vid in ids:
        ref = tx.memory_ref(vid)
        tx.audit(vid, "delete", actor, {"project_id": project_id, "type_id": ref["type_id"],
                                        "item_no": item_no, **(why or {})})
    for vid in ids:
        tx.delete_memory(vid)
    return len(ids)


def _purge_item(tx: WriteTx, project_id: str, item_no: int, actor: str | None,
                why: dict[str, Any]) -> int:
    """Hard-delete an item with everything merged into it (their text is its history),
    whatever state it is in, and the links of all of them. Every hard delete goes through
    here, so a secret saved by mistake can always be purged."""
    items = [item_no, *refs.merged_in(tx, project_id, item_no)]
    versions = sum(_purge(tx, project_id, n, actor, why) for n in items)
    tx.drop_links(project_id, items)
    tx.delete_board(project_id, items, include_trail=True)
    for n in items:
        tx.repoint_board_blocker(project_id, n, None)
    tx.delete_item_notes(project_id, items)
    trigram.forget_cached()  # nothing purged stays in this process's similarity caches
    return versions


def forget(item: str, *, project: str | None = None, force: bool = False,
           actor: str | None = None, reason: str | None = None) -> dict:
    """Withdraw an item: soft-invalidate its live version by default (history is kept,
    but no search shows it), or with ``force`` hard-delete every version of it.

    Items merged into it go with it: their text is part of its history. Forgetting an
    item that was itself merged into another cuts it out of that item's history (or,
    with ``force``, deletes it). An item already forgotten can still be hard-deleted.
    Hard delete is gated by ALLOW_HARD_DELETE and always writes an append-only audit
    row per version BEFORE the destructive DELETE. ``reason`` is kept in the audit trail.
    """
    settings = get_settings()
    actor = actor or _caller_actor()
    purge = force and settings.allow_hard_delete
    note = (reason or "").replace("\x00", "").strip()[:500]
    why = {"note": note} if note else {}
    with get_store().write() as tx:
        project_id = taxonomy.require_project_row(tx, project)["id"] if project else None
        loc = refs.locate(tx, item, project_id=project_id)
        pid, n, ref = loc.project_id, loc.item_no, loc.label
        head = refs.lock_head(tx, pid, n, ref)
        downgraded = {"hard_delete_disabled": True} if force and not purge else {}

        if head is None:
            into = tx.link_target(pid, n, "merged_into")
            if into is None:
                # Already forgotten: a soft forget kept its versions as history, and a
                # later hard delete must still be able to purge them (a secret saved by
                # mistake). Nothing is left to do softly.
                kept = tx.item_version_ids(pid, n)
                if purge and kept:
                    break_out = {"id": kept[-1], "item": ref, "deleted": True,
                                 "versions": _purge_item(tx, pid, n, actor, why),
                                 "followed_to": None}
                else:
                    raise refs.gone(tx, loc)
            else:
                last = tx.item_version_ids(pid, n)[-1]
                if purge:
                    break_out = {"id": last, "item": ref, "deleted": True,
                                 "versions": _purge_item(tx, pid, n, actor, why),
                                 "followed_to": None}
                else:
                    tx.audit(last, "forget_soft", actor,
                             {"unmerged_from": into, **downgraded, **why})
                    tx.unlink(pid, n, "merged_into")
                    tx.delete_board(pid, [n], include_trail=False)
                    tx.repoint_board_blocker(pid, n, None)
                    c_agent, _, _, c_origin, _ = board._caller()
                    tx.ack_item_notes(pid, n, acked_by_agent=c_agent,
                                      acked_by_actor=actor, acked_origin=c_origin)
                    break_out = {"id": last, "item": ref, "forgotten": True,
                                 "followed_to": None, **downgraded}
        else:
            board.guard_item_removal(tx, pid, n, head["id"], for_action="forget", actor=actor)
            followed_to = ref if loc.named_version and loc.named_version != head["id"] else None
            if purge:
                break_out = {"id": head["id"], "item": ref, "deleted": True,
                             "versions": _purge_item(tx, pid, n, actor, why),
                             "followed_to": followed_to}
            else:
                tx.soft_forget(head["id"])
                tx.delete_board(pid, [n], include_trail=False)
                tx.repoint_board_blocker(pid, n, None)
                c_agent, _, _, c_origin, _ = board._caller()
                tx.ack_item_notes(pid, n, acked_by_agent=c_agent,
                                  acked_by_actor=actor, acked_origin=c_origin)
                tx.audit(head["id"], "forget_soft", actor,
                         {**({"reason": "hard_delete_disabled"} if downgraded else {}), **why})
                break_out = {"id": head["id"], "item": ref, "forgotten": True,
                             "followed_to": followed_to, **downgraded}
    board.renew_caller_leases()
    return break_out
