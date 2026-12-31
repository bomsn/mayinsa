"""Item references: how an agent names an item, now and a month later.

An agent holds either the item number it was shown (``#42``, stable across every edit)
or a version id from an earlier result (a UUID; every version of an item resolves to
it). Both resolve to the item's live version. An item merged into another resolves to
that one, so a reference handed out before a merge keeps working.

Numbers are per project. An item shown outside its own project (a global preference
merged into a project's pack) is rendered qualified, ``global#12``, so acting on it
never lands on the current project's ``#12``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..store import ReadTx, Row, WriteTx
from .errors import Conflict, InvalidInput, NotFound, Rejected

# Project slugs are slugify()'d: lowercase alphanumerics and hyphens. ASCII digits only:
# '\d' alone would read other scripts' digits as item numbers.
# The universal cross-project space. Its 'always' preferences merge into every
# project's pinned block; its on_query types (pattern/note) surface on a hint.
GLOBAL_SLUG = "global"

_ITEM = re.compile(r"^\s*(?:([a-z0-9][a-z0-9-]*)?#)?(\d+)\s*$", re.ASCII | re.IGNORECASE)
_UUID = re.compile(r"^\s*[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\s*$")
_MAX_MERGE_HOPS = 50
# The largest item number there can be: a project's counter starts at 1 and an import
# carries numbers no larger (transfer.py), so a counter never nears the 64-bit limit and
# every number stays exact in any JSON reader (2^53). A reference past it names nothing,
# and is said so without asking a store that can't even bind it (SQLite: 64 bits).
MAX_ITEM_NO = 2**53


def render(item_no: int, project: str | None = None) -> str:
    """``#n``, or ``project#n`` for an item shown outside its own project."""
    return f"{project or ''}#{item_no}"


def number(rendered: str) -> int:
    """The item number in what ``render`` made."""
    return int(rendered.rpartition("#")[2])


_LOCK_ATTEMPTS = 5
_SAYS_NOW = 600  # of the words in force, when a change was written for older ones


def lock_head(tx: WriteTx, project_id: str, item_no: int, label: str) -> Row | None:
    """Lock the item's live version, following a concurrent edit.

    A writer that waited on the lock while another transaction wrote a new version finds
    the version it waited for expired, and the new one is not in its statement's
    snapshot. A fresh read sees the committed version; lock that one instead.
    """
    for _ in range(_LOCK_ATTEMPTS):
        head = tx.lock_item_head(project_id, item_no)
        if head or not tx.item_head(project_id, item_no):
            return head
    raise Conflict(f"{label} kept changing under concurrent edits. No changes were saved.")


@dataclass(frozen=True)
class Resolved:
    head: Row               # the live version (full row)
    item_no: int
    followed_to: str | None  # set when the reference named something other than the head
    project: str | None = None  # the qualifier of a ``project#n`` reference
    named_version: str | None = None  # the version id the reference gave, if any

    def label(self, item_no: int) -> str:
        """An item of this one's project, named the way the caller named this one."""
        return render(item_no, self.project)


@dataclass(frozen=True)
class Located:
    """The item a reference names, live or not."""
    project_id: str
    item_no: int
    qualified: str | None  # the project to name it with, when it isn't the caller's
    named_version: str | None  # the version id the reference gave, if any

    @property
    def label(self) -> str:
        return render(self.item_no, self.qualified)


def needs_project(ref: str) -> bool:
    """A bare item number (``#12``), which names an item only within a project; a
    ``project#12`` or a version id names its own."""
    m = _ITEM.match(str(ref))
    return bool(m) and not m.group(1)


def _parse_item_no(digits: str) -> int | None:
    """Parse an item number within ``MAX_ITEM_NO`` without hitting Python's 4300-digit
    ``int()`` conversion limit on untrusted input."""
    stripped = digits.lstrip("0") or "0"
    if len(stripped) > 20:
        return None
    n = int(stripped)
    return n if n <= MAX_ITEM_NO else None


def _short_digits(digits: str) -> str:
    stripped = digits.lstrip("0") or "0"
    return stripped if len(stripped) <= 32 else f"{stripped[:16]}..."


def qualified(ref: str, project_slug: str) -> str:
    """A bare item number as ``project#n``; any other reference as given."""
    m = _ITEM.match(str(ref))
    if not m or m.group(1):
        return ref
    n = _parse_item_no(m.group(2))
    return f"{project_slug}#{n}" if n is not None else f"{project_slug}#{m.group(2)}"


def apply_default_project(
    given: str | None,
    default_project: str | None,
    item_refs,
) -> tuple[str | None, list[str | None]]:
    """Scope bare ``#n`` refs to ``default_project`` when ``given`` is omitted, never
    narrowing version UUIDs or qualified ``project#n`` refs."""
    from . import hygiene

    refs_list = list(item_refs)
    given_clean = hygiene.given(given)
    if given_clean is not None:
        return given_clean, refs_list
    default_clean = hygiene.given(default_project)
    if default_clean is None:
        return None, refs_list
    named = [r for r in refs_list if hygiene.given(r) is not None]
    bare = [needs_project(r) for r in named]
    if not any(bare):
        return None, refs_list
    if all(bare):
        return default_clean, refs_list
    return None, [qualified(r, default_clean) if hygiene.given(r) is not None else r
                  for r in refs_list]


def locate(tx: ReadTx | WriteTx, ref: str, *, project_id: str | None) -> Located:
    """The item ``ref`` names, without requiring a live version. ``project_id`` is
    required for ``#n`` (numbers are per project). A qualified ``project#n`` names its
    own project. A version id must belong to ``project_id`` when one is given, except a
    version from the global project: its rows appear in every project's pack, so the id
    a pack hands out keeps working there (it is named ``global#n``)."""
    ref = str(ref)
    m = _ITEM.match(ref)
    if m:
        qualified = m.group(1).lower() if m.group(1) else None
        raw_digits = m.group(2)
        item_no = _parse_item_no(raw_digits)
        if qualified:
            proj = tx.project(qualified)
            if not proj:
                raise NotFound(f"no project {qualified!r} (from item reference {ref.strip()!r})")
            if item_no is None:
                raise NotFound(f"no item {qualified}#{_short_digits(raw_digits)}")
            return Located(proj["id"], item_no, qualified, None)
        if project_id is None:
            raise InvalidInput(f"{ref.strip()!r} is an item number; pass the project it belongs to")
        if item_no is None:
            raise NotFound(f"no item #{_short_digits(raw_digits)} in this project")
        return Located(project_id, item_no, None, None)
    if _UUID.match(ref):
        # A UUID is case-insensitive; stores hand ids out in lowercase (and SQLite
        # compares them as text).
        v = tx.version(ref.strip().lower())
        qualified = None
        if v and project_id is not None and v["project_id"] != project_id:
            owner = tx.project_by_id(v["project_id"])
            if not owner or owner["slug"] != GLOBAL_SLUG:
                v = None
            else:
                qualified = GLOBAL_SLUG
        if not v:
            raise NotFound(f"no memory {ref.strip()} in this project")
        if project_id is None:  # no frame to be relative to: say which project
            owner = tx.project_by_id(v["project_id"])
            qualified = owner["slug"] if owner else None
        return Located(v["project_id"], v["item_no"], qualified, v["id"])
    raise InvalidInput(f"{ref!r} is not an item reference; use the item number (e.g. #42) "
                       "or a memory id")


def gone(tx: ReadTx | WriteTx, loc: Located) -> NotFound:
    """Why an item with no live version and no merge to follow can't be acted on."""
    if not tx.item_versions(loc.project_id, loc.item_no):
        return NotFound(f"no item {loc.label}" + ("" if loc.qualified else " in this project"))
    return NotFound(f"{loc.label} was forgotten; it has no live version")


def merged_in(tx: ReadTx | WriteTx, project_id: str, item_no: int) -> list[int]:
    """Every item merged into this one, in number order. A merge points straight at the
    final item, so one hop is the rule; a longer chain is followed
    all the same, so a history or a purge never misses merged text."""
    found: set[int] = set()
    todo = [item_no]
    while todo:
        for merged in tx.merged_into(project_id, todo.pop()):
            if merged != item_no and merged not in found:
                found.add(merged)
                todo.append(merged)
    return sorted(found)


def resolve(tx: ReadTx | WriteTx, ref: str, *, project_id: str | None,
            lock: bool = False, follow_merges: bool = True) -> Resolved:
    """The live version ``ref`` names (see ``locate`` for what a reference may be).

    ``follow_merges=False`` is for acting on the item itself (merging it): an item
    already merged is reported, never silently swapped for the item it went into.
    """
    loc = locate(tx, ref, project_id=project_id)
    pid, item_no, qualified, named_version = (loc.project_id, loc.item_no, loc.qualified,
                                              loc.named_version)

    first = item_no
    for _ in range(_MAX_MERGE_HOPS):
        head = (lock_head(tx, pid, item_no, render(item_no, qualified)) if lock
                else tx.item_head(pid, item_no))
        if head:
            moved = item_no != first or (named_version is not None and head["id"] != named_version)
            return Resolved(head=head, item_no=item_no, project=qualified,
                            named_version=named_version,
                            followed_to=render(item_no, qualified) if moved else None)
        nxt = tx.link_target(pid, item_no, "merged_into")
        if nxt is None:
            break
        if not follow_merges:
            raise NotFound(f"{render(item_no, qualified)} was merged into "
                           f"{render(nxt, qualified)}; act on {render(nxt, qualified)} "
                           "if that is what you mean")
        item_no = nxt
    if item_no != first:
        raise NotFound(f"{render(first, qualified)} was merged into {render(item_no, qualified)}, "
                       "which was since forgotten")
    raise gone(tx, loc)


_WORDS = ("content", "title", "body")


def refuse_unseen(tx: ReadTx | WriteTx, target: Resolved) -> None:
    """New words were written against the ones their writer had read. When the reference names
    a version with other words, or an item merged into this one, those are not the words in
    force, and writing over them would lose what was changed since without anybody knowing."""
    if not target.followed_to:
        return
    named = tx.version(target.named_version) if target.named_version else None
    head = target.head
    if (named is None or named["item_no"] != target.item_no
            or any(named[part] != head[part] for part in _WORDS)):
        text = head["content"]
        raise Rejected(f"what you named is {target.followed_to} now, changed since: "
                       f"{text[:_SAYS_NOW]}{'...' if len(text) > _SAYS_NOW else ''} "
                       f"Nothing was saved. If your change still holds, make it to these words "
                       f"and name {target.followed_to}.")
