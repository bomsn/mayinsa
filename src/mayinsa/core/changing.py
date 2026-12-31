"""Changing an item: a new version of it, or merging it into another."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .. import extensions
from ..config import Settings, get_settings
from ..models_writes import RememberResult, WriteStatus
from ..store import WriteTx, get_store
from . import (
    areas,
    checks,
    dedup,
    hygiene,
    keys,
    kinds,
    refs,
    slugs,
    taxonomy,
    versions,
    writer,
)
from .errors import Conflict, InvalidInput, Rejected


def update(
    item: str,
    *,
    project: str | None = None,
    content: str | None = None,
    title: str | None = None,
    body: str | None = None,
    metadata: dict[str, Any] | None = None,
    fields: dict[str, Any] | None = None,
    status: str | None = None,
    niche: str | None = None,
    merged_into: str | None = None,
    origin: str | None = None,
    subject: str | None = None,
    check_on: str | None = None,
    said: str | None = None,
    create_missing: bool = False,
    allow_sensitive: bool = False,
    allow_meta: bool = False,
    source: str | None = None,
    actor: str | None = None,
) -> RememberResult:
    """Write a new version of an item (``#n`` with ``project``, or any version id).

    What isn't given carries over (a title only while the text stays the same); ``""`` clears a
    title, body or quote, and a ``None`` field or metadata value goes. ``merged_into`` retires
    it into another item, where references to it then lead. A later write with the key
    ``subject`` replaces it. ``check_on`` "none": never ask again.

    ``source``: the interface, by default the one before. ``actor``, else the caller, else the
    prior author made it. ``origin`` says who directed it, by default whoever is writing.
    """
    store = get_store()
    # body is not normalized: on an edit, body="" deliberately clears it. A subject sent
    # empty is "not given" (some clients fill every field with ""): a key can be changed
    # but never removed by accident, since an unkeyed rule can't be corrected by key.
    niche, status, origin, merged_into, subject = (
        hygiene.given(v) for v in (niche, status, origin, merged_into, subject))
    problem = hygiene.json_problem([metadata, fields, niche, merged_into, subject])
    if problem:
        return versions.rejected(f"metadata, fields, area, merged_into or subject {problem}")
    try:
        change = _Change(
            content=content, title=title, body=body,
            metadata=None if metadata is None else hygiene.as_stored(metadata), fields=fields,
            status=status, niche=niche, subject=subject, check_on=check_on, said=said,
            origin=origin if origin is None else kinds.check_origin(origin),
            create_missing=create_missing, allow_sensitive=allow_sensitive,
            allow_meta=allow_meta, source=source)
        with store.write() as tx:
            res = _apply(tx, change, item, project, merged_into, actor)
    except Rejected as e:
        return versions.rejected(e.reason)
    except Exception as e:  # allow-broad: each store has its own errors; the rest is raised
        # The row is locked, so only a concurrent write elsewhere (another live row taking the
        # same subject) lands here. Not retried: the edit was decided against what has changed.
        if store.is_retryable(e):
            raise Conflict("A matching entry was saved concurrently. No changes were saved.") from e
        raise
    return res


@dataclass(frozen=True)
class _Change:
    """What the caller asked for. None: as it was."""

    content: str | None
    title: str | None
    body: str | None
    metadata: dict[str, Any] | None
    fields: dict[str, Any] | None
    status: str | None
    niche: str | None
    subject: str | None
    check_on: str | None
    said: str | None
    origin: str | None
    create_missing: bool
    allow_sensitive: bool
    allow_meta: bool
    source: str | None

    def rewrites(self) -> bool:
        """Whether it gives new words, which were chosen for the ones they take the place of."""
        return any(v is not None for v in (self.content, self.title, self.body, self.said))

    def says_nothing(self) -> bool:
        return all(v is None for v in (self.content, self.title, self.body, self.metadata,
                                       self.fields, self.status, self.niche, self.subject,
                                       self.check_on, self.said))


def _apply(tx: WriteTx, change: _Change, item: str, project: str | None,
           merged_into: str | None, actor: str | None) -> RememberResult:
    project_id = taxonomy.require_project_row(tx, project)["id"] if project else None
    target = refs.resolve(tx, item, project_id=project_id, lock=True,
                          follow_merges=merged_into is None)
    if change.rewrites():
        refs.refuse_unseen(tx, target)
    edit = _Edit(tx, get_settings(), target, tx.type_by_id(target.head["type_id"]), change,
                 actor or versions.caller_actor() or target.head["created_by"])
    if merged_into is None:
        return edit.write()
    return edit.merge(merged_into, frame_id=project_id or target.head["project_id"])


# What makes a version differ from the one before it, and the part an agent's own idea may
# not touch on a rule the user set.
_WORDING = ("content", "title", "body", "status", "niche_id", "subject", "check_on", "said")
_COMPARED = (*_WORDING, "metadata", "fields")


class _Edit:
    """One change to one locked item. A refusal is raised (``Rejected``), so nothing of a
    refused change stays, not even an area it would have created."""

    def __init__(self, tx: WriteTx, settings: Settings, target: refs.Resolved, trow: dict,
                 change: _Change, editor: str | None) -> None:
        self.tx, self.settings, self.target, self.trow = tx, settings, target, trow
        self.change, self.editor, self.old = change, editor, target.head
        self.rule = trow["kind"] == "rule"
        self.ref = target.label(self.old["item_no"])
        self.by_agent = self.rule and (change.origin or writer.current().origin) == "agent"

    def merge(self, into_ref: str, *, frame_id: str) -> RememberResult:
        old = self.old
        if not self.change.says_nothing():
            raise InvalidInput("merged_into retires the item; send other changes separately")
        if self.by_agent and old["origin"] != "agent" and old["status"] in ("active", "retired"):
            raise Rejected(versions.not_yours(self.ref, old["status"], "merge it away"))
        return _merge(self.tx, self.target, into_ref, self.editor, frame_id=frame_id)

    def write(self) -> RememberResult:
        old, new = self.old, self._next()
        if all(new[c] == old[c] for c in _COMPARED):
            return RememberResult(
                status=WriteStatus.deduped, id=old["id"], item=self.ref,
                followed_to=self.target.followed_to,
                notes=versions.write_notes("nothing changed; no new version was written"))
        basis, _ = dedup.derive_dedup_basis(self.trow["content_schema"], new["metadata"],
                                            new["content"])
        d_hash = dedup.compute_dedup_hash(old["project_id"], old["type_id"], new["niche_id"],
                                          basis)
        other = self.tx.live_id_by_hash(d_hash, exclude_id=old["id"])
        if other:
            twin = versions.ref_of(self.tx, other, self.target.project)
            raise InvalidInput(f"Another active memory ({twin}) already contains this entry. "
                               "No changes were saved.")
        if self.by_agent:
            self._check_users_alone(new)
        put_in_force = self.rule and new["status"] == "active" and old["status"] != "active"
        # The user putting a proposal in force means what restating it means: when it was
        # proposed against a rule they set, it replaces that rule (never two contradictory
        # rules in force side by side).
        if put_in_force and old["status"] == "proposed":
            in_force = versions.proposed_against(self.tx, old)
            if in_force:
                return self._confirm(in_force, new)
        return self._store(new, d_hash, put_in_force)

    def _next(self) -> dict[str, Any]:
        """Every column a change can set, as the next version has it."""
        old, change, settings = self.old, self.change, self.settings
        content = (old["content"] if change.content is None else
                   hygiene.normalize(change.content))
        metadata = (old["metadata"] if change.metadata is None else
                    versions.patched(old["metadata"], change.metadata))
        problem = versions.meta_too_large(metadata, settings) or versions.carried_problem(metadata)
        if problem:
            raise Rejected(problem)
        hygiene.lint(content, char_limit=self.trow["char_limit"],
                     max_chars=settings.content_max_chars,
                     allow_sensitive=change.allow_sensitive, allow_meta=change.allow_meta)
        new = {
            "content": content, "metadata": metadata,
            "title": (versions.kept_title(None, content, old) if change.title is None else
                      hygiene.clean_title(change.title, allow_sensitive=change.allow_sensitive)),
            "body": (old["body"] if change.body is None else
                     hygiene.clean_body(change.body, max_chars=settings.body_max_chars,
                                        allow_sensitive=change.allow_sensitive)),
            "status": (kinds.check_status(self.trow["kind"], self.trow["slug"], change.status)
                       or old["status"]),
            "fields": kinds.merge_fields(old["fields"], self._given_fields()),
            "check_on": checks.day(self.tx, change.check_on, old["check_on"]),
            "said": (old["said"] if change.said is None else
                     hygiene.clean_said(change.said, allow_sensitive=change.allow_sensitive)),
        }
        new["niche_id"] = self._niche_id()
        return new | {"subject": _new_key(
            self.tx, self.target, self.trow, subject=change.subject, metadata=change.metadata,
            new_meta=metadata, new_status=new["status"], niche_id=new["niche_id"])}

    def _given_fields(self) -> dict[str, Any]:
        return kinds.check_fields(self.change.fields, self.trow["content_schema"])

    def _niche_id(self) -> str | None:
        if self.change.niche is None:
            return self.old["niche_id"]
        path = self.change.niche.strip()
        if path == slugs.PROJECT_WIDE:  # "" can't say it: clients send "" for "not given"
            return None
        find = (areas.ensure_niche_row if self.change.create_missing else
                areas.require_niche_row)
        return find(self.tx, self.old["project_id"], path)["id"]

    def _check_users_alone(self, new: dict[str, Any]) -> None:
        """The same guard as ``remember``: only the user puts a rule in force, and an agent
        never changes or reopens one the user set or retired."""
        old, users_own = self.old, self.old["origin"] != "agent"
        if old["status"] == "retired" and users_own:
            raise Rejected(versions.not_yours(self.ref, "retired"))
        if new["status"] == "active" and old["status"] != "active":
            raise Rejected(versions.AGENT_CANT_ENFORCE)
        if (old["status"] == "active" and users_own
                and any(new[c] != old[c] for c in _WORDING)):
            raise Rejected(versions.not_yours(self.ref, "active", "change it")
                           + " A change you suggest goes in with remember.")

    def _confirm(self, in_force: dict, new: dict[str, Any]) -> RememberResult:
        change = self.change
        return versions.confirm_proposal(
            self.tx, self.settings, self.trow, self.old, in_force, content=new["content"],
            body=new["body"] if change.body is not None else None,
            metadata=change.metadata or {}, fields=self._given_fields(),
            version={"title": new["title"] if change.title is not None else None,
                     "check_on": new["check_on"], "said": new["said"],
                     "source": change.source or self.old["source"], "created_by": self.editor,
                     "client": versions.caller_client(), "agent": versions.caller_agent()})

    def _store(self, new: dict[str, Any], d_hash: str, put_in_force: bool) -> RememberResult:
        old, status, kind = self.old, new["status"], self.trow["kind"]
        # the user editing confirms it as theirs, and putting a rule in force or
        # retiring/declining one (unless origin='agent') is the user's act
        declined = (self.rule and status == "retired" and old["status"] != "retired"
                    and not self.by_agent)
        origin = ("user" if self.change.origin == "user" or put_in_force or declined
                  else old["origin"])
        made = self.tx.supersede(
            old["id"], project_id=old["project_id"], type_id=old["type_id"], dedup_hash=d_hash,
            external_id=old["external_id"], source=self.change.source or old["source"],
            created_by=self.editor, origin=origin,
            # who wrote this version; unknown is unknown, never the previous writer
            client=versions.caller_client(), agent=versions.caller_agent(), **new,
        )
        versions.audit_decline(self.tx, kind, old, status, origin, made, self.editor)
        if kind == "item" and status in ("done", "dropped") and old["status"] != status:
            for each in extensions.installed():
                each.item_finished(self.tx, {**old, "id": made["id"]}, status, self.editor)
        # The missing reason matters when the rule says something anew or is put in
        # force; moving, re-keying or re-scoring it says nothing the reason would explain.
        said_anew = put_in_force or any(new[c] != old[c] for c in ("content", "body"))
        result = RememberResult(status=WriteStatus.updated, id=made["id"], item=self.ref,
                                superseded_id=old["id"], followed_to=self.target.followed_to)
        if not said_anew:
            result.notes = versions.write_notes(versions.text_stays_note(kind, new, old))
            return result
        now = {**old, **new, "origin": origin}
        result.notes = versions.write_notes(*versions.advice(self.trow, now, old))
        return versions.with_more(self.tx, result, extensions.Saved(
            now, self.trow, self.tx.hydrate([made["id"]])[made["id"]]["niche"], old,
            newly_in_force=put_in_force))


def _new_key(tx: WriteTx, target: refs.Resolved, trow: dict, *, subject: str | None,
             metadata: dict[str, Any] | None, new_meta: dict[str, Any],
             new_status: str | None, niche_id: str | None) -> str | None:
    """The key a later write with the same key replaces. An explicit subject is the caller's
    choice. Otherwise a key that came from the type's key metadata follows that metadata: a
    stale key would let a later write for the new key create a second live value instead of
    superseding this one. A subject given explicitly at write time is never re-derived."""
    old, canonical = target.head, trow["merge_mode"] == "canonical"
    key = old["subject"]
    if subject is not None:
        if (old["status"] == "proposed" and new_status == "active"
                and versions.proposed_against(tx, old)):
            # putting the proposal in force replaces the rule it was proposed against,
            # and the proposal takes over that rule's key
            raise InvalidInput(f"putting {target.label(old['item_no'])} in force replaces the "
                               "rule it was suggested against and takes its key; change the key "
                               "in a separate update. No changes were saved.")
        if not canonical:
            raise InvalidInput(f"type {trow['slug']!r} keeps no key: each of its entries "
                               "stands on its own. No changes were saved.")
        key = dedup.derive_subject([], {}, "canonical", subject)
    elif metadata is not None and canonical and trow["subject_keys"]:
        made_of = list(trow["subject_keys"])
        was_derived = dedup.derive_subject(made_of, old["metadata"], "canonical", None) == key
        derived = dedup.derive_subject(made_of, new_meta, "canonical", None)
        if was_derived and derived is not None:
            key = derived
    if (key, niche_id) != (old["subject"], old["niche_id"]):
        taken = keys.taken(tx, old["type_id"], key, niche_id, but=(old["id"],))
        if taken:
            raise InvalidInput(f"{versions.ref_of(tx, taken, target.project)} already holds "
                               f"subject {key!r} there; update or forget that one instead. No "
                               "changes were saved.")
    return key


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
    for each in extensions.installed():
        each.before_item_leaves(tx, head, "merge", editor)
    tx.soft_forget(head["id"])
    versions.merge_link(tx, head["project_id"], source.item_no, target.item_no, editor)
    tx.audit(head["id"], "merge", editor, {"item_no": source.item_no, "into": target.item_no})
    src, dst = source.label(source.item_no), source.label(target.item_no)
    return RememberResult(status=WriteStatus.updated, id=target.head["id"],
                          item=dst, superseded_id=head["id"],
                          followed_to=dst if target.followed_to else None,
                          notes=versions.write_notes(
                              f"{src} merged into {dst}: references to {src} now lead to {dst}, "
                              f"and its text stays in {dst}'s history"))
