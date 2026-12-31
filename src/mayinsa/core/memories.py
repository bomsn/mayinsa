"""Saving: ``remember``, on stable items (``changing`` updates them, ``forgetting`` withdraws).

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

import logging
from dataclasses import dataclass
from typing import Any

from ..config import Settings, get_settings
from ..extensions import Saved
from ..models_writes import RememberResult, WriteStatus
from ..store import Store, WriteTx, get_store
from . import (
    adding,
    areas,
    checks,
    dedup,
    hygiene,
    keys,
    kinds,
    merge,
    refs,
    taxonomy,
    versions,
    writer,
)
from .errors import InvalidInput, Rejected

logger = logging.getLogger(__name__)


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
    title: str | None = None,
    body: str | None = None,
    fields: dict[str, Any] | None = None,
    status: str | None = None,
    origin: str | None = None,
    supersedes: str | None = None,
    check_on: str | None = None,
    said: str | None = None,
) -> RememberResult:
    """Save one entry. ``content`` is the one-line summary (strictly linted); ``title`` its
    short name; ``body`` the long-form rationale, kept verbatim; ``said`` what the person
    wrote, word for word. ``origin`` says who directed
    it: 'user', or 'agent' for something the agent inferred on its own. Left out, it is
    whoever is writing: the person in the browser and on the command line, otherwise the app
    (``writer``). An agent's rule waits as 'proposed'. ``supersedes`` names an item (#n or
    id) this write is the new version of. ``check_on`` is the day the person is asked whether
    it still holds.
    """
    settings = get_settings()
    store = get_store()
    niche, subject, external_id, status, origin, supersedes = (
        hygiene.given(v) for v in (niche, subject, external_id, status, origin, supersedes))
    metadata = metadata or {}
    problem = hygiene.json_problem([metadata, fields, subject, external_id, supersedes])
    if problem:
        return versions.rejected(f"metadata, fields, subject or external_id {problem}")
    metadata = hygiene.as_stored(metadata)  # its key and dedup basis are what is stored
    created_by = created_by or versions.caller_actor()
    too_large = versions.meta_too_large(metadata, settings)
    if too_large:
        return versions.rejected(too_large)
    try:
        origin = kinds.check_origin(origin or writer.current().origin)
    except Rejected as e:
        return versions.rejected(e.reason)

    try:
        entry = _Entry(
            project=project, niche=niche, type=type, content=content, metadata=metadata,
            subject=subject, external_id=external_id, source=source, created_by=created_by,
            title=title, body=body, said=said, fields=fields, status=status, origin=origin,
            supersedes=supersedes, check_on=check_on, allow_sensitive=allow_sensitive,
            allow_meta=allow_meta, create_missing=create_missing)
        res = versions.with_retries(store, lambda: _remember_once(store, settings, entry))
    except Rejected as e:
        return versions.rejected(e.reason)
    return res


@dataclass(frozen=True)
class _Entry:
    """What the writer gave, with ``origin`` and ``created_by`` settled."""

    project: str
    niche: str | None
    type: str
    content: str
    metadata: dict[str, Any]
    subject: str | None
    external_id: str | None
    source: str
    created_by: str | None
    title: str | None
    body: str | None
    said: str | None
    fields: dict[str, Any] | None
    status: str | None
    origin: str
    supersedes: str | None
    check_on: str | None
    allow_sensitive: bool
    allow_meta: bool
    create_missing: bool


def _remember_once(store: Store, settings: Settings, given: _Entry) -> RememberResult:
    metadata, origin, supersedes = given.metadata, given.origin, given.supersedes
    with store.write() as tx:
        # Resolve scope. Typo guard: unless create_missing, a non-existent project, niche
        # or type is an error (a typo must NOT silently mint a new on_query/log type whose
        # memories never surface as pinned, nor a niche no context() call will look in).
        if given.create_missing:
            proj = taxonomy.ensure_project_row(tx, given.project)
        else:
            proj = taxonomy.require_project_row(tx, given.project)
        niche_row, pending_default = areas.to_write_in(tx, proj, given.niche, create=given.create_missing)
        niche_id = niche_row["id"] if niche_row else None
        path = niche_row["slug"] if niche_row else pending_default
        type_row = taxonomy.type_to_write(tx, proj, given.type, create=given.create_missing)
        if type_row["archived_at"] is not None:
            # no read lists or surfaces an archived type's entries unless it is named, so
            # a write there would be saved where nobody looks
            raise InvalidInput(f"type {type_row['slug']!r} is archived: its entries are no "
                               "longer surfaced or listed. Save it under another type.")
        kind = type_row["kind"]

        clean = hygiene.normalize(given.content)
        try:
            hygiene.lint(clean, char_limit=type_row["char_limit"],
                         max_chars=settings.content_max_chars,
                         allow_sensitive=given.allow_sensitive, allow_meta=given.allow_meta)
            clean_title = hygiene.clean_title(given.title, allow_sensitive=given.allow_sensitive)
            clean_body = hygiene.clean_body(given.body, max_chars=settings.body_max_chars,
                                            allow_sensitive=given.allow_sensitive)
            said = hygiene.clean_said(given.said, allow_sensitive=given.allow_sensitive)
            status = kinds.check_status(kind, type_row["slug"], given.status)
            new_fields = kinds.check_fields(given.fields, type_row["content_schema"])
        except Rejected as e:
            return versions.rejected(e.reason)

        subj = dedup.derive_subject(
            list(type_row["subject_keys"] or []), metadata, type_row["merge_mode"], given.subject,
            type_row["content_schema"])
        basis, is_keyed = dedup.derive_dedup_basis(type_row["content_schema"], metadata, clean)
        d_hash = dedup.compute_dedup_hash(proj["id"], type_row["id"], niche_id, basis)
        version = dict(project_id=proj["id"], niche_id=niche_id, type_id=type_row["id"],
                       subject=subj, content=clean, title=clean_title, metadata=metadata,
                       dedup_hash=d_hash, external_id=given.external_id, source=given.source,
                       created_by=given.created_by, origin=origin,
                       client=versions.caller_client(), agent=versions.caller_agent(),
                       check_on=checks.day(tx, given.check_on), said=said)

        followed_to = None
        confirmed = False
        if supersedes is not None:
            target = _superseded(tx, supersedes, proj["id"], type_row)
            followed_to = target.followed_to
            old = target.head
            same_fact = False
        else:
            action = merge.decide(
                merge.Write(project_id=proj["id"], type_id=type_row["id"],
                            merge_mode=type_row["merge_mode"], niche_id=niche_id, niche=path,
                            content=clean, subject=subj, dedup_hash=d_hash,
                            is_keyed=is_keyed, external_id=given.external_id,
                            scope=dedup.key_scope(type_row["content_schema"], metadata),
                            here_only=dedup.one_each(type_row["content_schema"])),
                merge.ForANewArea(tx) if pending_default else tx,
                neardup_threshold=settings.neardup_threshold,
            )
            if isinstance(action, merge.Add):
                if kind == "rule" and origin == "agent" and status not in (None, "proposed"):
                    return versions.rejected(versions.AGENT_CANT_ENFORCE)
                if pending_default is not None:
                    niche_id = areas.ensure_niche_row(tx, proj["id"], pending_default)["id"]
                    version["niche_id"] = niche_id
                    version["dedup_hash"] = dedup.compute_dedup_hash(
                        proj["id"], type_row["id"], niche_id, basis)
                return adding.new_item(tx, settings, type_row, version, path, kind=kind, status=status,
                            body=clean_body, fields=new_fields, is_keyed=is_keyed,
                            notes=versions.write_notes(versions.unkeyed_note(type_row, subj)))
            old_id = action.id if isinstance(action, merge.Dedup) else action.old_id
            old = tx.lock_live(old_id)
            if not old:
                raise versions.Raced(old_id)
            same_fact = isinstance(action, merge.Dedup)
            if (same_fact and kind == "rule" and status is None and origin != "agent"
                    and old["status"] == "proposed"):
                status = "active"  # the user restating an agent's proposal confirms it
                confirmed = True
                in_force = versions.proposed_against(tx, old)
                if in_force:
                    return versions.confirm_proposal(
                        tx, settings, type_row, old, in_force, content=clean, body=clean_body,
                        metadata=metadata, fields=new_fields, version=version)
            # A match on the key or on normalized text is the same entry, but if its wording
            # changed (a new outcome, a flipped sign) the new text is kept as a new version.
            asked = checks.day(tx, given.check_on, old["check_on"])
            reworded = clean != old["content"] and (
                is_keyed or not merge.same_figures(old["content"], clean))
            if same_fact and not reworded and not adding.says_more(
                    old, metadata, version, clean_body, new_fields, status, asked):
                tx.bump_salience(old["id"])
                return RememberResult(status=WriteStatus.deduped, id=old["id"],
                                      item=refs.render(old["item_no"]))

        # A rule the agent inferred never changes one the user set, and only the user
        # puts a rule in force. Restating a user's rule with more detail is fine (the rule
        # itself is unchanged); a different rule for the same key waits beside it as a
        # proposal, so nothing in force changes without the user. Its reason (the body,
        # shown as +why) is part of the rule: an agent's theory of why must never read as
        # the user's.
        by_agent = kind == "rule" and origin == "agent"
        if by_agent and status == "active" and old["status"] != "active":
            return versions.rejected(versions.AGENT_CANT_ENFORCE)
        if by_agent and old["status"] in ("active", "retired") and old["origin"] != "agent":
            ref = refs.render(old["item_no"])
            if old["status"] == "retired" and (same_fact or supersedes is not None):
                return versions.rejected(versions.not_yours(ref, "retired"))
            if not same_fact:
                return adding.beside(tx, settings, type_row, old, version, basis=basis,
                                     metadata=metadata, body=clean_body, fields=new_fields,
                                     is_keyed=is_keyed)
            denied = _the_users_alone(old, {
                **version, "status": status, "body": clean_body,
                "check_on": checks.day(tx, given.check_on, old["check_on"])})
            if denied:
                return versions.rejected(versions.not_yours(ref, "active", denied))

        # A new version of an existing item: everything the write leaves unsaid carries
        # over (metadata merges, a null removing a key; the canonical key stays unless
        # the write names a new one),
        # so adding a body never strips the key a later correction needs to find it.
        if kind == "rule" and status is None and origin != "agent":
            status = "active"  # a user restating a rule puts it in force
        if same_fact and origin == "agent":
            version["origin"] = old["origin"]  # adding detail doesn't change who set it
        merged_meta = versions.patched(old["metadata"], metadata)
        too_large = (versions.meta_too_large(merged_meta, settings)
                     or versions.carried_problem(merged_meta))
        if too_large:
            return versions.rejected(too_large)
        # The key changes only when this write names one (explicitly or through every key
        # field); re-deriving from merged metadata would re-key an explicit subject.
        new_subject = subj or old["subject"]

        # A correction keeps the entry's reach: written from a narrower area it stays at
        # the wider scope it already had (moving a project-wide rule into one niche would
        # hide it from every other pack); narrowing takes an explicit update(niche=...).
        old_path = tx.hydrate([old["id"]])[old["id"]]["niche"]
        kept_path = keys.wider(old_path, path)
        if kept_path == path:
            if pending_default is not None:
                niche_id = areas.ensure_niche_row(tx, proj["id"], pending_default)["id"]
            kept_niche_id = niche_id
        else:
            kept_niche_id = old["niche_id"]
        basis, _ = dedup.derive_dedup_basis(type_row["content_schema"], merged_meta, clean)
        version.update(
            niche_id=kept_niche_id, subject=new_subject, metadata=merged_meta,
            external_id=given.external_id or old["external_id"],
            dedup_hash=dedup.compute_dedup_hash(proj["id"], type_row["id"], kept_niche_id, basis),
            title=versions.kept_title(clean_title, clean, old),
            body=clean_body if clean_body is not None else old["body"],
            fields=kinds.merge_fields(old["fields"], new_fields),
            status=status if status is not None else old["status"],
            check_on=checks.day(tx, given.check_on, old["check_on"]), said=said or old["said"],
        )
        # If the user restates an agent's proposal from inside a narrower department (so
        # initial hash lookup missed the wider-scoped proposal and matched the rule by
        # key), confirm that proposal instead of rejecting as a duplicate of it.
        if kind == "rule" and origin != "agent" and old["status"] in ("active", "retired"):
            cand_id = tx.live_id_by_hash(version["dedup_hash"], exclude_id=old["id"])
            if cand_id:
                cand = tx.lock_live(cand_id)
                if cand and cand["status"] == "proposed":
                    in_force = versions.proposed_against(tx, cand)
                    if in_force and in_force["id"] == old["id"]:
                        return versions.confirm_proposal(
                            tx, settings, type_row, cand, old, content=clean, body=clean_body,
                            metadata=metadata, fields=new_fields, version=version)
        clash = versions.identity_clash(tx, old, version)
        if clash:
            return versions.rejected(clash)
        notes = []
        if confirmed:
            notes.append(f"confirmed: {refs.render(old['item_no'])} is now in force")
        elif kind == "rule" and version["status"] == "proposed":
            notes.append(versions.PROPOSED)
        if kept_path != path:
            notes.append(f"kept in {_scope_name(kept_path)}, the wider scope it already had; "
                         f"to narrow it, update it with area={path!r}")
        notes += versions.advice(type_row, version, old)
        new = tx.supersede(old["id"], **version)
        versions.audit_decline(tx, kind, old, version["status"], version["origin"], new,
                               given.created_by)
        result = RememberResult(
            status=WriteStatus.updated, id=new["id"], item=refs.render(new["item_no"]),
            superseded_id=old["id"],
            replaced=versions.echo(old) if version["content"] != old["content"] else None,
            moved_from_niche=_scope_name(old_path) if kept_path != old_path else None,
            followed_to=followed_to, notes=versions.write_notes(*notes))
        return versions.with_more(tx, result, Saved(
            {**version, "item_no": new["item_no"]}, type_row, kept_path, old,
            newly_in_force=confirmed))


# What only the person changes about a rule they set, and what doing it is called.
_USERS_ALONE = {"status": "change its status", "subject": "re-key it",
                "body": "change its reason (the body)", "title": "rename it",
                "said": "change what they said", "check_on": "set the day to check it"}


def _the_users_alone(old: dict, version: dict) -> str | None:
    """What an agent restating the user's rule would change about it, if anything."""
    return next((act for column, act in _USERS_ALONE.items()
                 if version[column] is not None and version[column] != old[column]), None)


def _superseded(tx: WriteTx, ref: str, project_id: str, type_row: dict) -> refs.Resolved:
    """The item a write says it is the new version of."""
    target = refs.resolve(tx, ref, project_id=project_id, lock=True)
    if target.head["project_id"] != project_id:
        raise Rejected(f"{target.label(target.item_no)} is in another project; supersedes must "
                       "name an item in this project")
    if target.head["type_id"] != type_row["id"]:
        raise Rejected(f"{refs.render(target.item_no)} is not a {type_row['slug']!r}; supersedes "
                       "must name an item of the same type")
    refs.refuse_unseen(tx, target)
    return target


def _scope_name(path: str | None) -> str:
    return path or "(project-wide)"
