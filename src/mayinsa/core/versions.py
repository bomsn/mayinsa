"""What every write of a new version shares, whether it saves (``memories``), changes
(``changing``) or takes back a delete (``reinstate``): what carries over, what an app may not
do on its own, what the writer is told, and the uniqueness the store keeps."""

from __future__ import annotations

import json
import time
from typing import Any

from .. import extensions, identity
from ..config import Settings
from ..models_writes import RememberResult, WriteNote, WriteStatus
from ..store import Store, WriteTx
from . import dedup, hygiene, keys, kinds, refs, slugs, writer
from .errors import Conflict

MAX_RETRIES = 6
# An app says whose words these are; when it says nothing they count as the app's own, so
# nothing an app came up with is in force unasked.
USER_SAID_IT = 'if the user told you this themselves, send it again with origin="user"'
AGENT_CANT_ENFORCE = ("an agent's rule starts as a suggestion; only the user puts a rule in "
                       f"force ({USER_SAID_IT})")
SUMMARY_ECHO = 120  # chars of a replaced summary echoed back to the caller
# What an agent is told when its rule waits for the user: it must not act as if it applied.
PROPOSED = ("saved as a suggested rule: waiting for the user's yes, not in force until then. Tell "
             f"them; {USER_SAID_IT}")


def not_yours(ref: str, status: str, act: str = "") -> str:
    """Why an app's own idea doesn't touch a rule the user set or retired."""
    if status == "retired":
        return (f"{ref} is a rule the user retired; an agent can't change or reopen it on its "
                f"own. Ask the user, or {USER_SAID_IT}.")
    return (f"{ref} is a rule the user set; an agent can't {act} on its own. Ask the user, or "
            f"{USER_SAID_IT}.")


class Raced(Exception):
    """The row a decision was based on changed before it could be locked: decide again."""


def caller_actor() -> str | None:
    caller = identity.current()
    return caller.actor if caller else None


def caller_client() -> str | None:
    caller = identity.current()
    return caller.client if caller else None


def caller_agent() -> str | None:
    caller = identity.current()
    raw = hygiene.given(caller.agent) if caller else None
    return slugs.slugify_agent(raw) if raw is not None else None


def echo(row: dict, project: str | None = None) -> str:
    return f"{refs.render(row['item_no'], project)}: {_short(row['content'])}"


def _short(text: str) -> str:
    return text if len(text) <= SUMMARY_ECHO else text[:SUMMARY_ECHO - 1] + "\u2026"


def write_notes(*notes: str | WriteNote | None) -> list[WriteNote]:
    return [n if isinstance(n, WriteNote) else WriteNote(text=n) for n in notes if n]


def rejected(reason: str) -> RememberResult:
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


def title_note(status: str | None, content: str, title: str | None,
               replaced: dict | None = None) -> WriteNote | None:
    """A memory longer than a title, without one. The title is what a person scans, and what
    names a rule where a pack has no room for all of it; a short text is its own. Said too when
    new wording leaves the old title behind."""
    if status == "retired" or title or len(content) <= hygiene.TITLE_MAX_CHARS:
        return None
    lost = ("its old title went with the old wording" if replaced and replaced["title"]
            else "no title")
    return WriteNote(code="no_title", text=(
        f"{lost}: add one with update(item, project, title=<the whole point as a sentence of at "
        f"most {hygiene.TITLE_MAX_CHARS} characters>)"))


def text_stays_note(kind: str, version: dict, replaced: dict) -> WriteNote | None:
    """A rule given a new title or new words of the person's, and no new text. An app that means
    to change the rule believes it did, while every other one goes on following the text. One
    that adds what a save asked for (``title_note``, ``words_note``) means no change."""
    if kind != "rule" or version["status"] == "retired" or writer.current().is_owner:
        return None
    asked = {"title": title_note(replaced["status"], replaced["content"], replaced["title"]),
             "said": not replaced["said"]}
    if not any(version[c] and version[c] != replaced[c] and not asked[c] for c in asked):
        return None
    return WriteNote(code="text_stays", text=(
        f'the rule itself was not changed. It still says "{_short(version["content"])}". If '
        "that no longer holds, change it with update(item, project, content=<what holds now>)"))


def words_note(kind: str, version: dict, replaced: dict | None) -> WriteNote | None:
    """A rule the person gave, without their own words, or with those of the rule it was
    before: only the app that heard them can add the right ones, and they are what shows later
    whether it understood the rule rightly."""
    said, changed = version["said"], replaced and replaced["content"] != version["content"]
    if (kind != "rule" or version["origin"] != "user" or version["status"] == "retired"
            or writer.current().is_owner or (said and not (changed and said == replaced["said"]))):
        return None
    lack = ("the words kept beside it are from before this change: if they said it anew, add that"
            if said else "their own words are missing: add them")
    return WriteNote(code="no_words", text=(
        f"{lack} with update(item, project, said=<the sentence they wrote, copied exactly>)"))


def advice(type_row: dict, version: dict, replaced: dict | None = None) -> list[WriteNote | None]:
    """What a new version still lacks, for whoever wrote it to add."""
    kind, status = type_row["kind"], version["status"]
    return [reason_note(kind, status, version["body"]),
            None if kinds.is_ledger(type_row["content_schema"])
            else title_note(status, version["content"], version["title"], replaced),
            words_note(kind, version, replaced)]


def with_more(tx: WriteTx, result: RememberResult, saved: extensions.Saved) -> RememberResult:
    """The answer to a write, with what an extension has to say about it."""
    for each in extensions.installed():
        for section in each.save_sections(tx, saved):
            if section.hint:
                result.notes.append(WriteNote(code=section.name, text=section.hint))
            if section.lines:
                result.sections.append(section)
    return result


def kept_title(given: str | None, content: str, *earlier: dict) -> str | None:
    """The title a new version carries: the one this write gives, else the one an earlier
    version had for the same words. A title never outlives its text, or a pack would name a
    corrected rule by what it used to say."""
    if given is not None:
        return given
    return next((r["title"] for r in earlier if r["content"] == content and r["title"]), None)


def patched(metadata: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """A new version's metadata: the write's keys over the old ones, and a key the write
    sets to null removed (JSON Merge Patch, RFC 7396, one level deep), the way a null
    field removes a score. Without it a key could never be taken away again."""
    merged = {**metadata, **patch}
    return {k: v for k, v in merged.items() if not (k in patch and patch[k] is None)}


def carried_problem(metadata: dict) -> str | None:
    """A version's merged metadata that no store can keep: only a hand edit of
    the file can have stored a NaN or an infinity, which every new version carries over
    unless the write removes it; said in words, with the way to remove it."""
    problem = hygiene.json_problem(metadata)
    if problem:
        return (f"this item's stored metadata {problem}, which no store keeps: send that "
                "key as null in metadata to remove it")
    return None


def meta_too_large(metadata: dict, settings: Settings) -> str | None:
    size = len(json.dumps(metadata).encode("utf-8"))
    if size > settings.metadata_max_bytes:
        return f"metadata too large: {size} bytes > limit {settings.metadata_max_bytes}"
    return None


def with_retries(store: Store, fn):
    last_exc: Exception | None = None
    for attempt in range(MAX_RETRIES):
        try:
            return fn()
        except Raced as e:
            last_exc = e
        except Exception as e:  # allow-broad: each store has its own errors; the rest is raised
            if not store.is_retryable(e):
                raise
            last_exc = e
        # brief escalating backoff to break lock-step contention
        time.sleep(0.01 * (attempt + 1))
    assert last_exc is not None
    raise Conflict("The entry kept changing under concurrent writes. No changes were "
                   "saved.") from last_exc


def identity_clash(tx: WriteTx, head: dict, version: dict, *,
                   also_replacing: str | None = None) -> str | None:
    """A new version of ``head`` may not take the exact text, canonical key or external
    id another live item holds (``also_replacing`` is a row this write retires too)."""
    mine = {head["id"], also_replacing}
    other = tx.live_id_by_hash(version["dedup_hash"], exclude_id=head["id"])
    if other and other not in mine:
        return (f"identical entry {ref_of(tx, other)} is already live; forget or merge one "
                "of them instead of making both say the same thing")
    taken = keys.taken(tx, version["type_id"], version["subject"], version["niche_id"],
                       but=(head["id"], also_replacing))
    if taken:
        return f"{ref_of(tx, taken)} already holds the key {version['subject']!r}"
    if version["external_id"] is not None:
        holder = tx.live_id_by_external_id(version["project_id"], version["type_id"],
                                           version["external_id"])
        if holder and holder not in mine:
            return f"{ref_of(tx, holder)} already holds external id {version['external_id']!r}"
    return None


def proposed_against(tx: WriteTx, proposal: dict) -> dict | None:
    """The rule an agent's proposal was kept beside (active or retired, still holding its
    key/scope), if it still lives."""
    target = tx.link_target(proposal["project_id"], proposal["item_no"], "relates")
    if target is None:
        return None
    rule = tx.lock_item_head(proposal["project_id"], target)
    if rule and rule["type_id"] == proposal["type_id"] and rule["status"] in ("active", "retired"):
        return rule
    return None


def confirm_proposal(tx: WriteTx, settings: Settings, type_row: dict, proposal: dict,
                     rule: dict, *, content: str, body: str | None, metadata: dict[str, Any],
                     fields: dict[str, Any], version: dict) -> RememberResult:
    """The user restating an agent's proposal that sits beside a rule they set means
    "this replaces my rule". The rule keeps its number, key and scope and takes the
    proposal's wording; the proposal is merged into it. Never two contradictory rules
    in force, and never a key collision."""
    merged_meta = patched({**rule["metadata"], **proposal["metadata"]}, metadata)
    too_large = meta_too_large(merged_meta, settings)
    if too_large:
        return rejected(too_large)
    basis, _ = dedup.derive_dedup_basis(type_row["content_schema"], merged_meta, content)
    new_version = dict(
        project_id=rule["project_id"], niche_id=rule["niche_id"], type_id=rule["type_id"],
        subject=rule["subject"], content=content, metadata=merged_meta,
        dedup_hash=dedup.compute_dedup_hash(rule["project_id"], rule["type_id"],
                                            rule["niche_id"], basis),
        external_id=rule["external_id"], source=version["source"],
        created_by=version["created_by"], client=version["client"], agent=version["agent"],
        origin="user", status="active",
        title=kept_title(version["title"], content, proposal, rule),
        check_on=version["check_on"] or proposal["check_on"] or rule["check_on"],
        said=version["said"] or proposal["said"] or rule["said"],
        body=body if body is not None else (proposal["body"] or rule["body"]),
        fields=kinds.merge_fields(kinds.merge_fields(rule["fields"], proposal["fields"]), fields),
    )
    clash = identity_clash(tx, rule, new_version, also_replacing=proposal["id"])
    if clash:
        return rejected(clash)
    tx.soft_forget(proposal["id"])
    merge_link(tx, rule["project_id"], proposal["item_no"], rule["item_no"],
               version["created_by"])
    new = tx.supersede(rule["id"], **new_version)
    result = RememberResult(
        status=WriteStatus.updated, id=new["id"], item=refs.render(rule["item_no"]),
        superseded_id=rule["id"], replaced=echo(rule),
        notes=write_notes(f"{refs.render(proposal['item_no'])} confirmed: it replaces "
                          f"{refs.render(rule['item_no'])}, which keeps its number",
                          *advice(type_row, new_version, rule)))
    return with_more(tx, result, extensions.Saved(
        {**new_version, "item_no": rule["item_no"]}, type_row,
        tx.niche_path(rule["niche_id"]) if rule["niche_id"] else None, rule))


def audit_decline(tx: WriteTx, kind: str, old: dict, new_status: str | None,
                  new_origin: str | None, new: dict, actor: str | None) -> None:
    """Record a user declining a proposed rule in the append-only audit trail across every
    write path (an agent withdrawing its own proposal is not a user decline)."""
    if (kind == "rule" and old["status"] == "proposed" and new_status == "retired"
            and new_origin != "agent"):
        tx.audit(new["id"], "decline_proposal", actor,
                 {"project_id": old["project_id"], "item_no": old["item_no"],
                  "previous_id": old["id"]})


def ref_of(tx: WriteTx, memory_id: str, project: str | None = None) -> str:
    """The item a version belongs to, named in the caller's frame (``project`` qualifies
    it when the caller named the edited item as ``project#n``)."""
    v = tx.version(memory_id)
    return refs.render(v["item_no"], project) if v else memory_id


def merge_link(tx: WriteTx, project_id: str, source: int, target: int,
               editor: str | None) -> None:
    """Record that ``source`` lives on in ``target``. Whatever was merged into the source
    belongs to the target from now on: a merge always points straight at the final item,
    so history and forgetting reach every merged item in one hop. Every path that merges
    (a merge, a confirmed proposal) goes through here."""
    tx.add_link(project_id, source, target, "merged_into", editor)
    tx.repoint_merges(project_id, source, target)
    for each in extensions.installed():
        each.item_withdrawn(tx, project_id, source, editor, merged_into=target)
