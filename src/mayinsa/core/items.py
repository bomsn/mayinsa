"""Complete reads over items: list, rank, search, get.

``context`` pushes what is always relevant; these answer what an agent is asked
directly: "what's still open?", "what has the best ROI?", "what did we decide about
X?", "show me #42". A list is complete and counted: every match is reachable through
its cursor, each page fits the caller's token budget, and whatever is left out by
default (finished work) is counted and named, never silently dropped.

Items are rendered as one compact line each (see ``FORMAT``); ``get`` returns the full
item. A page's size is measured on the compact text an agent reads (``render``).
Decisions live here; the store only fetches rows.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from math import isfinite
from typing import Any

from ..models import (
    GetResult,
    ItemDetail,
    ItemPage,
    ListedItem,
    RankPage,
    SearchResult,
    VersionInfo,
)
from ..store import ItemScope, ReadTx, Row, get_store
from . import board, hygiene, kinds, notes, refs, render
from .errors import InvalidInput, MemError
from .ranking import estimate_tokens
from .taxonomy import (
    require_niche_row,
    require_project_row,
    require_type_row,
    resolve_scope_niche_ids,
    slugify_agent,
    slugify_path,
)

FORMAT = render.ITEM_FORMAT

DEFAULT_PAGE_TOKENS = 2000
# A listing shows the gist of each item; get() returns all of it. Search shows whole
# summaries, since an agent may save what it was shown and dedup must still match it.
LIST_SUMMARY_CHARS = 200
# A page must fit at least one line (a capped summary plus its columns and extras).
MIN_PAGE_TOKENS = 500
MAX_PAGE_TOKENS = 20000
# get() returns whole bodies, so its budget is larger: by default under the 10,000
# tokens at which Claude Code warns, and at most under the 50,000 characters past which
# it moves a tool result into a file instead of the agent's context (12,000 tokens of
# ASCII text is 48,000 characters; other text counts a token per character).
DEFAULT_GET_TOKENS = 10000
MAX_GET_TOKENS = 12000

# Orders by position or time; any other sort is by score: 'roi' or a typed field
# (``rank``), so "what's on our list?" and "what has the best ROI?" are one tool.
SORTS = ("newest", "oldest", "touched")
GROUPS = ("type", "kind", "status", "niche", "agent")
MAX_GET = 25
MAX_SEARCH = 50
_SIMILAR_SHOWN = 5

_ALL_STATUSES = tuple(sorted({s for v in kinds.STATUSES.values() for s in v}))


# --------------------------------------------------------------------------- scope


def _types(tx: ReadTx, project_id: str, *, kind: str | None, type: str | None) -> dict[str, Row]:
    """The types a read covers: the named one (even if archived), else every live type
    of ``kind`` (or of every kind)."""
    if kind is not None and kind not in kinds.KINDS:
        raise InvalidInput(f"unknown kind {kind!r}; one of: {', '.join(kinds.KINDS)}")
    if type:
        row = require_type_row(tx, project_id, type)
        if kind and row["kind"] != kind:
            raise InvalidInput(f"type {row['slug']!r} holds {row['kind']}s, not {kind}s")
        return {row["id"]: row}
    return {r["id"]: r for r in tx.type_rows(project_id)
            if r["archived_at"] is None and (kind is None or r["kind"] == kind)}


def _statuses(status: str | None) -> tuple[frozenset[str] | None, bool]:
    """(the statuses asked for, whether finished ones are left out).

    Nothing asked: everything except finished work. 'all': everything. Otherwise the
    named statuses, comma-separated (e.g. 'open,active')."""
    if status is None or not status.strip():
        return None, True
    names = frozenset(s.strip().lower() for s in status.split(",") if s.strip())
    if names == {"all"}:
        return None, False
    if "all" in names:
        raise InvalidInput("status 'all' already includes every status; pass it alone")
    unknown = sorted(names - set(_ALL_STATUSES))
    if unknown:
        raise InvalidInput(f"unknown status {unknown[0]!r}; one of: {', '.join(_ALL_STATUSES)}, "
                           "or 'all'")
    return names, False


def _wanted(row: Row, named: frozenset[str] | None, hide_finished: bool) -> bool:
    if named is not None:
        return row["status"] in named
    return not (hide_finished and row["status"] in kinds.FINISHED_STATUSES)


# --------------------------------------------------------------------------- lines


_SINCE_REL = re.compile(r"^([1-9][0-9]*)([mhdw])$", re.ASCII | re.IGNORECASE)
_SINCE_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$", re.ASCII)
_SINCE_TS = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", re.ASCII | re.IGNORECASE)
_MAX_SINCE_DAYS = 36500
_UNIT_SECONDS = {"m": 60, "h": 3600, "d": 86400, "w": 7 * 86400}


def _parse_since(value: str | None) -> tuple[str, timedelta | datetime] | None:
    """Parse ``since`` as a relative duration (``30m``, ``24h``, ``7d``, ``2w``) or an
    ISO 8601 date / timestamp in UTC. Returns ``(canonical_spec, delta_or_dt)``."""
    raw = hygiene.given(value)
    if raw is None:
        return None
    s = raw.strip()
    m = _SINCE_REL.fullmatch(s)
    if m:
        amount, unit = int(m.group(1)), m.group(2).lower()
        seconds = amount * _UNIT_SECONDS[unit]
        if seconds > _MAX_SINCE_DAYS * 86400:
            raise InvalidInput(f"since {value!r} is too large (at most {_MAX_SINCE_DAYS} days)")
        return f"{amount}{unit}", timedelta(seconds=seconds)
    if _SINCE_DATE.fullmatch(s):
        try:
            dt = datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=UTC)
        except ValueError:
            raise InvalidInput(f"invalid since date {value!r}; use a duration like '30m', "
                               "'24h', '7d', '2w', YYYY-MM-DD, or an ISO timestamp in UTC") from None
        return dt.isoformat(), dt
    if _SINCE_TS.match(s):
        try:
            dt = datetime.fromisoformat(s)
            dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
        except (ValueError, OverflowError):
            raise InvalidInput(f"invalid since timestamp {value!r}; use a duration like '30m', "
                               "'24h', '7d', '2w', YYYY-MM-DD, or an ISO timestamp in UTC") from None
        return dt.isoformat(), dt
    raise InvalidInput(f"invalid since {value!r}; use a duration like '30m', '24h', '7d', "
                       "'2w', YYYY-MM-DD, or an ISO timestamp in UTC")


def _resolve_since(parsed: tuple[str, timedelta | datetime] | None,
                   began: int) -> datetime | None:
    if parsed is None:
        return None
    target = parsed[1]
    if isinstance(target, timedelta):
        try:
            return _at(began) - target
        except OverflowError as e:
            raise InvalidInput(_BAD_CURSOR) from e
    return target


def _entry(row: Row, now: datetime, similar: list[str] | None = None) -> ListedItem:
    touched = row["touched_at"]
    age = max(0, (now - touched).days)
    fields = dict(row["fields"] or {})
    return ListedItem(
        item=refs.render(row["item_no"]), item_no=row["item_no"], id=row["id"],
        type=row["type"], kind=row["kind"], status=row["status"], summary=row["content"],
        niche=row["niche"], fields=fields, roi=kinds.roi(fields), touched_at=touched,
        age_days=age, body_chars=row["body_chars"], origin=row["origin"],
        saved_at=row["saved_at"], client=row["client"], agent=row.get("agent"),
        similar=similar or [], live=row["live"],
        stale=(row["live"] and row["kind"] == "item"
               and row["status"] in kinds.STALE_ITEM_STATUSES
               and age >= kinds.STALE_AFTER_DAYS),
    )


def line(e: ListedItem, *, show_roi: bool = False, max_summary: int | None = None) -> str:
    """One item as a page shows it (``FORMAT``): ``#142 idea open @gtm/reddit i4 e2 c3
    41d: summary [extras] [agent 2026-10-03 via claude-code]``. ``max_summary`` caps the
    summary on a word boundary, marking the cut. Kinds without a status (records, notes)
    show none. A rule's body is its reason, so it reads ``+why``."""
    head = [e.item, e.type]
    if not e.live:
        head.append("old-version")
    elif e.status:
        head.append(e.status)
    if e.niche:
        head.append(f"@{e.niche}")
    sc = render.scores(e.fields, e.roi, show_roi=show_roi)
    if sc:
        head.append(sc)
    head.append(f"{e.age_days}d" + (" stale" if e.stale else ""))
    summary = render.clip(e.summary, max_summary if max_summary is not None else 1_000_000)
    extras = []
    if e.body_chars:
        extras.append(f"{'+why' if e.kind == 'rule' else '+body'} {e.body_chars} chars")
    if e.board_tag:
        extras.append(e.board_tag)
    if e.changed:
        extras.append("changed since this listing began")  # listed (again) at the end
    if e.similar:
        shown = e.similar[:_SIMILAR_SHOWN]
        more = len(e.similar) - len(shown)
        extras.append("similar: " + ", ".join(shown) + (f" +{more} more" if more else ""))
    tail = f" [{'; '.join(extras)}]" if extras else ""
    tag = render.provenance(e.origin, e.saved_at, e.client, e.agent)
    return f"{' '.join(head)}: {summary}{tail}" + (f" {tag}" if tag else "")


def rendered_tokens(result: ItemPage | SearchResult) -> int:
    """Tokens of a result as an agent reads it (the compact text MCP sends)."""
    text = render.search(result) if isinstance(result, SearchResult) else render.page(result)
    return estimate_tokens(text)


_MAX_MERGE_HOPS = 50


def _live_end(tx: ReadTx, project_id: str, item_no: int, live: bool,
              seen: dict[int, int | None]) -> int | None:
    """The live item a link end stands for now: itself, or (merged) the item it went
    into, so a duplicate warning outlives a merge. None when it was forgotten."""
    if live:
        return item_no
    if item_no not in seen:
        n: int | None = item_no
        for _ in range(_MAX_MERGE_HOPS):
            n = tx.link_target(project_id, n, "merged_into")
            if n is None or tx.item_head(project_id, n):
                break
        seen[item_no] = n
    return seen[item_no]


def _similar_map(tx: ReadTx, project_id: str, item_nos: list[int]) -> dict[int, list[str]]:
    """Live items each of these may duplicate (possible_dup links, either direction),
    its own and those of the items merged into it: a duplicate warning outlives a merge.
    Read for the items shown only, so what a line says doesn't depend on what else the
    listing's filters let in."""
    wanted = set(item_nos)
    links: list[Row] = []
    reached, frontier = set(wanted), sorted(wanted)
    for _ in range(_MAX_MERGE_HOPS):  # merges point at the item that lives: one hop, but
        if not frontier:               # an older build's chains may still be longer
            break
        batch = tx.links_of(project_id, frontier)
        links += batch
        frontier = sorted({k["from_item"] for k in batch if k["kind"] == "merged_into"
                           and k["to_item"] in reached and k["from_item"] not in reached})
        reached.update(frontier)
    out: dict[int, set[int]] = {}
    seen: dict[int, int | None] = {}
    for link in links:
        if link["kind"] != "possible_dup":
            continue
        a = _live_end(tx, project_id, link["from_item"], link["from_live"], seen)
        b = _live_end(tx, project_id, link["to_item"], link["to_live"], seen)
        if a is not None and b is not None and a != b:
            if a in wanted:
                out.setdefault(a, set()).add(b)
            if b in wanted:
                out.setdefault(b, set()).add(a)
    return {n: [refs.render(o) for o in sorted(others)] for n, others in out.items()}


# --------------------------------------------------------------------------- paging


def _budget(budget: int | None, default: int = DEFAULT_PAGE_TOKENS,
            maximum: int = MAX_PAGE_TOKENS) -> int:
    if budget is None:
        return default
    return max(MIN_PAGE_TOKENS, min(int(budget), maximum))


def _fingerprint(**filters: Any) -> str:
    return hashlib.sha1(json.dumps(filters, sort_keys=True).encode()).hexdigest()[:12]


_BAD_CURSOR = "cursor is not one this server returned; start again without it"


def _encode_cursor(fingerprint: str, key: tuple, began: int,
                   project: Row | None = None) -> str:
    data: dict[str, Any] = {"f": fingerprint, "k": list(key), "t": began}
    if project is not None:  # what a later page checks the project against
        data["p"], data["u"] = project["slug"], _us(project["updated_at"])
    raw = json.dumps(data, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


# The server's cursors are a few hundred characters (the longest part is a group's slug,
# which no one writes 48,000 characters long); this bounds what a forged one costs to
# decode. Depth is the decoder's own limit (RecursionError, refused like the rest).
_MAX_CURSOR = 65536


def _parse_cursor(cursor: str) -> tuple[tuple, str, int, dict[str, Any]]:
    """(the last key served, the listing it was made for, when that began in
    microseconds, the whole decoded cursor), or refused in words if this server can't
    have made it."""
    if len(cursor) > _MAX_CURSOR:
        raise InvalidInput(_BAD_CURSOR)
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        key, made_for, began = tuple(data["k"]), data["f"], data["t"]
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError,
            binascii.Error) as e:
        raise InvalidInput(_BAD_CURSOR) from e
    # the start is a whole number of microseconds, as the server wrote it: never coerced
    if isinstance(began, bool) or not isinstance(began, int) or not isinstance(made_for, str):
        raise InvalidInput(_BAD_CURSOR)
    return key, made_for, began, data


def _same_listing(made_for: str, fingerprint: str) -> None:
    if made_for != fingerprint:
        raise InvalidInput("cursor belongs to a listing with different filters or sort; "
                           "pass the same filters, or start again without it")


def _decode_cursor(cursor: str, fingerprint: str) -> tuple[tuple, int]:
    """(the last key served, when the listing began in microseconds)."""
    key, made_for, began, _ = _parse_cursor(cursor)
    _same_listing(made_for, fingerprint)
    return key, began


def _listing_cursor(cursor: str, fingerprint: str, project: Row) -> tuple[tuple, int]:
    """A list or ranking cursor, refused when an import filled or replaced the project
    since the listing's first page: the restored items carry the file's older times, so
    the listing would read them as untouched since it began and could serve them
    nowhere. The cursor carries the project row's ``updated_at`` as that page read it,
    and only an import changes it once the project exists (transfer._restore): any
    difference is a restore, whatever the clocks say and whoever else holds a
    transaction open. (A cursor from an older build carries none: nothing to compare.)"""
    key, made_for, began, data = _parse_cursor(cursor)
    seen = data.get("u")
    if data.get("p") == project["slug"] and seen is not None and seen != _us(project["updated_at"]):
        raise InvalidInput(f"project {project['slug']!r} was restored from an export since "
                           "this listing began; list it again from the start (without the "
                           "cursor)")
    _same_listing(made_for, fingerprint)
    return key, began


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_US = timedelta(microseconds=1)


def _us(at: datetime) -> int:
    """A time as whole microseconds since the epoch, exactly, as the stores compare
    times (a float timestamp is exact only until 2286, measured)."""
    return ((at if at.tzinfo else at.replace(tzinfo=UTC)) - _EPOCH) // _US


def _at(us: int) -> datetime:
    return _EPOCH + timedelta(microseconds=us)


# A listing's order as the store spells it (base.py item_rows): one (column, descending?)
# per key part, ending in the item number, which is unique, so the order is total.
def _order(sort: str, group_by: str | None) -> list[tuple[str, bool]]:
    cols = [(f"group_{group_by}", False)] if group_by else []
    if sort == "newest":
        return cols + [("item_no", True)]
    if sort == "oldest":
        return cols + [("item_no", False)]
    if sort == "touched":
        return cols + [("touched", True), ("item_no", True)]
    return cols + [("unscored", False), ("score", True), ("item_no", False)]


_CHANGED_ORDER = [("item_no", False)]


def _score(e: ListedItem, field: str | None) -> float | None:
    score = e.roi if field is None else e.fields.get(field)
    if isinstance(score, (int, float)) and not isinstance(score, bool):
        return float(score)
    return None


def _sort_key(e: ListedItem, sort: str, group_by: str | None, field: str | None = None) -> tuple:
    """The key a cursor carries, in the order the store serves: ``_order`` for items
    untouched since the listing began, then (``changed``) the rest by number."""
    if e.changed:
        return (1, e.item_no)
    if sort == "newest":
        key: tuple = (-e.item_no,)
    elif sort == "oldest":
        key = (e.item_no,)
    elif sort == "touched":
        key = (-_us(e.touched_at), -e.item_no)
    else:  # by score: scored first, highest first; unscored after, by number
        score = _score(e, field)
        key = (0 if score is not None else 1, -score if score is not None else 0.0, e.item_no)
    if group_by:
        key = (getattr(e, group_by) or "",) + key
    return (0,) + key


_MAX_INT = 2**62


def _key_values(key: tuple, order: list[tuple[str, bool]]) -> tuple[bool, list]:
    """(changed?, the column values) a cursor's key names: the inverse of ``_sort_key``.
    The key comes back from the client, so anything this server can't have made is
    refused in words."""
    def whole(v: Any) -> int:
        if isinstance(v, bool) or not isinstance(v, int) or abs(v) > _MAX_INT:
            raise InvalidInput(_BAD_CURSOR)
        return v

    if not key or key[0] not in (0, 1) or isinstance(key[0], bool):
        raise InvalidInput(_BAD_CURSOR)
    if key[0] == 1:
        if len(key) != 2:
            raise InvalidInput(_BAD_CURSOR)
        return True, [whole(key[1])]
    parts = key[1:]
    if len(parts) != len(order):
        raise InvalidInput(_BAD_CURSOR)
    values: list = []
    for (name, desc), v in zip(order, parts, strict=True):
        if name.startswith("group_"):
            # text a store can bind: no NUL (Postgres refuses it), no lone surrogate
            if not isinstance(v, str) or "\x00" in v:
                raise InvalidInput(_BAD_CURSOR)
            try:
                v.encode("utf-8")
            except UnicodeEncodeError as e:
                raise InvalidInput(_BAD_CURSOR) from e
            values.append(v)
        elif name == "item_no":
            values.append(-whole(v) if desc else whole(v))
        elif name == "touched":
            try:
                values.append(_at(-whole(v)))
            except OverflowError as e:
                raise InvalidInput(_BAD_CURSOR) from e
        elif name == "unscored":
            if whole(v) not in (0, 1):
                raise InvalidInput(_BAD_CURSOR)
            values.append(v)
        else:  # score, served highest first: the key holds its negation
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise InvalidInput(_BAD_CURSOR)
            try:
                score = -float(v)
            except OverflowError as e:
                raise InvalidInput(_BAD_CURSOR) from e
            if not isfinite(score):
                raise InvalidInput(_BAD_CURSOR)
            values.append(score)
    return False, values


# Rows read per query: a page is usually a few dozen lines, so the first read is small;
# a page of short lines at a large budget reads more, in growing steps.
_FIRST_READ = 64
_MAX_READ = 1024


def _rows(tx: ReadTx, scope: ItemScope, *, sort: str, group_by: str | None,
          field: str | None, began: int, after: tuple | None, now: datetime,
          ) -> Iterator[tuple[tuple, ListedItem]]:
    """(key, entry) in listing order from just past ``after``. Complete under concurrent
    writes: an item touched after the listing began (a new item, an edit, a reopened or
    moved one, a re-score) may have entered the order behind the cursor, where later
    pages would never serve it; it comes after every other item instead, by number,
    marked ``changed``, so it is listed, possibly a second time."""
    order = _order(sort, group_by)
    changed, start = _key_values(after, order) if after is not None else (False, None)
    phases = ([] if changed else [(False, order, start)]) + [
        (True, _CHANGED_ORDER, start if changed else None)]
    try:
        began_at = _at(began)  # from the cursor, which the client hands back
    except OverflowError as e:
        raise InvalidInput(_BAD_CURSOR) from e
    size = _FIRST_READ
    for is_changed, cols, values in phases:
        seen: set[int] = set()
        while True:
            rows = tx.item_rows(scope, changed=is_changed, began=began_at, order=cols,
                                after=values, field=field, limit=size)
            for r in rows:
                if r["item_no"] in seen:  # the store's order and the key disagree
                    raise RuntimeError(f"listing order repeated #{r['item_no']}")
                seen.add(r["item_no"])
                e = _entry(r, now)
                e.changed = is_changed
                key = _sort_key(e, sort, group_by, field)
                yield key, e
            if len(rows) < size:
                break
            values = _key_values(key, order)[1]
            size = min(size * 2, _MAX_READ)


def _fit(source: Iterator[tuple[tuple, ListedItem]], budget: int, fingerprint: str,
         began: int, render_line: Callable[[ListedItem], str],
         similar: Callable[[list[int]], dict[int, list[str]]],
         build: Callable[[list[ListedItem], list[str], str | None], Any],
         project: Row | None = None,
         board_tags: Callable[[list[int]], dict[int, str]] | None = None) -> Any:
    """The largest page of ``source`` (already past the cursor) that renders within
    ``budget`` tokens, with a cursor to the rest. Always at least one item, so a
    listing can't stall (MIN_PAGE_TOKENS, and capping what a page repeats, make that
    item fit).

    Lines are read only while they could still fit: a page holds its lines and more,
    and an estimate never shrinks as text is added, so once the lines alone are over
    the budget, no page holding them fits. Similar items, which only lengthen a line,
    are read for those candidates alone."""
    cands: list[tuple[tuple, ListedItem]] = []
    ascii_chars = other = 0  # of the candidates' lines joined, as estimate_tokens counts
    over = False
    for key, e in source:
        text = render_line(e)
        ascii_ = len(text.encode("ascii", "ignore"))
        ascii_chars += ascii_ + (1 if cands else 0)  # the line break joining it
        other += len(text) - ascii_
        cands.append((key, e))
        if (ascii_chars + 3) // 4 + other > budget:
            over = True
            break
    if over and len(cands) > 1:
        cands.pop()  # it pushed the lines over: no page that holds it fits
        more = True
    elif over:  # one line over the budget alone is still a page
        more = next(source, None) is not None
    else:
        more = False
    nos = [e.item_no for _, e in cands]
    found = similar(nos)
    tags = board_tags(nos) if board_tags else {}
    for _, e in cands:
        e.similar = found.get(e.item_no) or []
        e.board_tag = tags.get(e.item_no)
    lines = [render_line(e) for _, e in cands]

    def page(n: int) -> Any:
        rest = (_encode_cursor(fingerprint, cands[n - 1][0], began, project)
                if n and (n < len(cands) or more) else None)
        return build([e for _, e in cands[:n]], lines[:n], rest)

    if not cands:
        return page(0)
    if not more:
        whole = page(len(cands))
        if rendered_tokens(whole) <= budget:
            return whole
    best, lo, hi = page(1), 2, len(cands) if more else len(cands) - 1
    while lo <= hi:  # with a cursor present, size grows with every added line
        mid = (lo + hi) // 2
        candidate = page(mid)
        if rendered_tokens(candidate) <= budget:
            best, lo = candidate, mid + 1
        else:
            hi = mid - 1
    return best


def _groups(counts: dict[str, int], budget: int) -> dict[str, int]:
    """Counts per group, largest first, within a third of the page budget; the rest are
    summed under one key, so the counts always add up to the total."""
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    shown: dict[str, int] = {}
    for i, (g, n) in enumerate(ordered):
        rest = ordered[i:]
        line_ = ", ".join(f"{k} {v}" for k, v in {**shown, g: n, "(9999 more groups)": 0}.items())
        if estimate_tokens(line_) > budget // 3:
            shown[f"({len(rest)} more groups)"] = sum(c for _, c in rest)
            break
        shown[g] = n
    return shown


# --------------------------------------------------------------------------- list


class _Scope:
    """What a listing covers and what it counts, read once per page.

    ``listed`` is the store's scope of the items served; ``kept`` are the count rows
    (base.py item_tally) of the same items, ``hidden`` the finished ones left out by
    default (per status), ``archived`` how many live items sit in archived types (never
    listed unless the type is named, but never silently missing either)."""

    def __init__(self, tx: ReadTx, project_id: str, types: dict[str, Row], niche: str | None,
                 named: frozenset[str] | None, hide_finished: bool, kind: str | None,
                 type: str | None, field: str | None = None, *,
                 agent: str | None = None, since: datetime | None = None,
                 board_stage: str | None = None, claimed_by: str | None = None,
                 stale_at: datetime | None = None):
        niche_ids = None
        if niche:
            path = require_niche_row(tx, project_id, niche)["slug"]
            niche_ids = tx.niche_subtree_ids(project_id, path)
        self.types = types
        self.listed = ItemScope(
            project_id, list(types), niche_ids,
            statuses=sorted(named) if named is not None else None,
            not_statuses=sorted(kinds.FINISHED_STATUSES) if named is None and hide_finished else None,
            agent=agent, since=since, board_stage=board_stage,
            claimed_by=claimed_by, stale_at=stale_at)
        self.kept: list[Row] = []
        self.hidden: dict[str, int] = {}
        for r in tx.item_tally(ItemScope(project_id, list(types), niche_ids,
                                         agent=agent, since=since, board_stage=board_stage,
                                         claimed_by=claimed_by, stale_at=stale_at), field):
            if _wanted(r, named, hide_finished):
                self.kept.append(r)
            elif named is None:
                self.hidden[r["status"]] = self.hidden.get(r["status"], 0) + r["n"]
        self.archived = 0
        if type is None:
            archived_ids = [r["id"] for r in tx.type_rows(project_id)
                            if r["archived_at"] is not None and (kind is None or r["kind"] == kind)]
            self.archived = sum(r["n"] for r in tx.item_tally(
                ItemScope(project_id, archived_ids, niche_ids, agent=agent, since=since,
                          board_stage=board_stage, claimed_by=claimed_by, stale_at=stale_at), None)
                if _wanted(r, named, hide_finished))
        self.total = sum(r["n"] for r in self.kept)

    def groups(self, group_by: str) -> dict[str, int]:
        counts: dict[str, int] = {}
        for r in self.kept:
            g = (self.types[r["type_id"]]["slug" if group_by == "type" else "kind"]
                 if group_by in ("type", "kind") else r[group_by])  # status, niche, agent
            g = g or f"(no {group_by})"
            counts[g] = counts.get(g, 0) + r["n"]
        return counts


def _hidden_note(hidden: dict[str, int], archived: int) -> tuple[dict[str, int] | None, str | None]:
    notes = []
    if hidden:
        counts = ", ".join(f"{n} {s}" for s, n in sorted(hidden.items()))
        notes.append(f"Not shown: {counts} (finished). Pass status='all' to include them.")
    if archived:
        notes.append(f"{archived} item(s) in archived types are not listed; "
                     "pass type=<slug> to list one.")
    return (hidden or None), (" ".join(notes) or None)


def _board_tags_map(tx: ReadTx, project_id: str, item_nos: list[int],
                    now: datetime) -> dict[int, str]:
    rows = tx.board_rows_for_items(project_id, item_nos)
    out: dict[int, str] = {}
    for item_no, row in rows.items():
        tag = board.inline_tag(row, now)
        if tag:
            out[item_no] = tag
    return out


def list_items(project: str, *, kind: str | None = None, type: str | None = None,
               status: str | None = None, niche: str | None = None,
               agent: str | None = None, since: str | None = None,
               stage: str | None = None, claimed_by: str | None = None,
               sort: str = "newest", group_by: str | None = None,
               cursor: str | None = None, budget: int | None = None) -> ItemPage:
    """Every live item matching the filters, counted and paged by token budget.

    ``niche`` covers that niche and everything under it. ``status`` defaults to
    everything not finished (done/dropped/retired are counted in ``hidden``). ``agent``
    filters to items whose live version was written by that named agent; ``since`` keeps
    versions recorded at or after a duration (``24h``, ``7d``, ``2w``) or ISO date/time.
    ``stage`` and ``claimed_by`` filter by live coordination board state.
    A sort by score ('roi', or a typed field) is a ranking: see ``rank``."""
    kind, type, status, niche, agent, since, stage, claimed_by, group_by, cursor = (
        hygiene.given(v) for v in (kind, type, status, niche, agent, since, stage,
                                   claimed_by, group_by, cursor))
    sort = hygiene.given(sort) or "newest"
    if sort not in SORTS:
        if group_by is not None:
            raise InvalidInput(f"group_by can't be combined with a sort by score ({sort!r})")
        return rank(project, by=sort, kind=kind, type=type, status=status, niche=niche,
                    agent=agent, since=since, stage=stage, claimed_by=claimed_by,
                    cursor=cursor, budget=budget)
    if group_by is not None and group_by not in GROUPS:
        raise InvalidInput(f"unknown group_by {group_by!r}; one of: {', '.join(GROUPS)}")
    agent_slug = slugify_agent(agent) if agent is not None else None
    since_parsed = _parse_since(since)
    board_stage = board.normalize_stage(stage, allow_active=True)
    claimed_norm = board.normalize_claimed_by(claimed_by)
    named, hide_finished = _statuses(status)
    if named is None and board_stage in board.FINISHED_STAGES:
        hide_finished = False
    budget = _budget(budget)

    with get_store().read() as tx:
        now = tx.now()
        proj = require_project_row(tx, project)
        fp: dict[str, Any] = dict(project=proj["id"], kind=kind, type=type, status=status,
                                  sort=sort, group_by=group_by,
                                  niche=slugify_path(niche) if niche else None)
        if agent_slug is not None:
            fp["agent"] = agent_slug
        if since_parsed is not None:
            fp["since"] = since_parsed[0]
        if board_stage is not None:
            fp["board_stage"] = board_stage
        if claimed_norm is not None:
            fp["claimed_by"] = claimed_norm
        fingerprint = _fingerprint(**fp)
        after, began = (_listing_cursor(cursor, fingerprint, proj) if cursor
                        else (None, _us(tx.listing_start())))
        since_at = _resolve_since(since_parsed, began)
        stale_at = _at(began) if claimed_norm == "stale" else None
        types = _types(tx, proj["id"], kind=kind, type=type)
        scope = _Scope(tx, proj["id"], types, niche, named, hide_finished, kind, type,
                       agent=agent_slug, since=since_at, board_stage=board_stage,
                       claimed_by=claimed_norm, stale_at=stale_at)
        # the per-group overview comes once, with the first page
        groups = (_groups(scope.groups(group_by), budget) if group_by and after is None
                  else None)
        hidden_counts, note = _hidden_note(scope.hidden, scope.archived)

        def build(entries: list[ListedItem], lines: list[str], next_cursor: str | None) -> ItemPage:
            return ItemPage(project=proj["slug"], total=scope.total, returned=len(entries),
                            next_cursor=next_cursor, format=FORMAT, items=lines,
                            groups=groups, hidden=hidden_counts, note=note, entries=entries)

        rows = _rows(tx, scope.listed, sort=sort, group_by=group_by, field=None, began=began,
                     after=after, now=now)
        page = _fit(rows, budget, fingerprint, began,
                    lambda e: line(e, max_summary=LIST_SUMMARY_CHARS),
                    lambda nos: _similar_map(tx, proj["id"], nos), build, project=proj,
                    board_tags=lambda nos: _board_tags_map(tx, proj["id"], nos, now))
    board.renew_caller_leases()
    return page


# --------------------------------------------------------------------------- rank


def _scored_long_ago(at: Any, now: datetime) -> bool:
    try:
        when = datetime.fromisoformat(at) if isinstance(at, str) else None
    except ValueError:
        return False
    if when is not None and when.tzinfo is None:  # a time without a zone is UTC
        when = when.replace(tzinfo=UTC)
    return when is not None and now - when >= timedelta(days=kinds.STALE_AFTER_DAYS)


def rank(project: str, *, by: str = "roi", kind: str | None = None, type: str | None = None,
         status: str | None = None, niche: str | None = None,
         agent: str | None = None, since: str | None = None,
         stage: str | None = None, claimed_by: str | None = None,
         cursor: str | None = None, budget: int | None = None) -> RankPage:
    """Items in exact score order (ROI = impact x confidence / effort, or one typed
    field), highest first; ties by item number. Unscored items follow every scored one,
    counted, never dropped. Defaults to items (the backlog) not yet finished."""
    kind, type, status, niche, agent, since, stage, claimed_by, cursor = (
        hygiene.given(v) for v in (kind, type, status, niche, agent, since, stage,
                                   claimed_by, cursor))
    by = hygiene.given(by) or "roi"
    defaulted_kind = kind is None and type is None
    if defaulted_kind:
        kind = "item"
    agent_slug = slugify_agent(agent) if agent is not None else None
    since_parsed = _parse_since(since)
    board_stage = board.normalize_stage(stage, allow_active=True)
    claimed_norm = board.normalize_claimed_by(claimed_by)
    named, hide_finished = _statuses(status)
    if named is None and board_stage in board.FINISHED_STAGES:
        hide_finished = False
    budget = _budget(budget)
    field = None if by == "roi" else by

    with get_store().read() as tx:
        now = tx.now()
        proj = require_project_row(tx, project)
        fp: dict[str, Any] = dict(project=proj["id"], rank=by, kind=kind, type=type,
                                  status=status, niche=slugify_path(niche) if niche else None)
        if agent_slug is not None:
            fp["agent"] = agent_slug
        if since_parsed is not None:
            fp["since"] = since_parsed[0]
        if board_stage is not None:
            fp["board_stage"] = board_stage
        if claimed_norm is not None:
            fp["claimed_by"] = claimed_norm
        fingerprint = _fingerprint(**fp)
        after, began = (_listing_cursor(cursor, fingerprint, proj) if cursor
                        else (None, _us(tx.listing_start())))
        since_at = _resolve_since(since_parsed, began)
        stale_at = _at(began) if claimed_norm == "stale" else None
        types = _types(tx, proj["id"], kind=kind, type=type)
        if field is not None:
            known = set().union(*(kinds.field_names(t["content_schema"]) for t in types.values()))
            if field not in known:
                fields_ = f", or a typed field: {', '.join(sorted(known))}" if known else ""
                raise InvalidInput(f"unknown sort {field!r}; one of: {', '.join(SORTS)}, "
                                   f"roi{fields_}")
        scope = _Scope(tx, proj["id"], types, niche, named, hide_finished, kind, type, field,
                       agent=agent_slug, since=since_at, board_stage=board_stage,
                       claimed_by=claimed_norm, stale_at=stale_at)
        total = scope.total
        scored = sum(r["n"] for r in scope.kept
                     if (r["roi_scored"] if field is None else r["field_scored"]))
        stale_scores = (sum(1 for at in tx.scored_times(scope.listed, field)
                            if _scored_long_ago(at, now)) if scored else 0)
        hidden_counts, note = _hidden_note(scope.hidden, scope.archived)
        if total - scored:
            unscored_note = (f"{total - scored} unscored item(s) follow the ranked ones; "
                             f"score them with update(item, fields={{impact, effort, confidence}}).")
            note = f"{unscored_note} {note}" if note else unscored_note
        if not total and defaulted_kind:
            empty = "Nothing to rank: a sort by score covers items (kind=item) unless you pass kind or type."
            note = f"{empty} {note}" if note else empty

        def build(entries: list[ListedItem], lines: list[str], next_cursor: str | None) -> RankPage:
            return RankPage(project=proj["slug"], by=by, total=total, returned=len(entries),
                            next_cursor=next_cursor, format=FORMAT, items=lines,
                            scored=scored, unscored=total - scored,
                            stale_scores=stale_scores, hidden=hidden_counts, note=note,
                            entries=entries)

        rows = _rows(tx, scope.listed, sort="score", group_by=None, field=field, began=began,
                     after=after, now=now)
        page = _fit(rows, budget, fingerprint, began,
                    lambda e: line(e, show_roi=field is None, max_summary=LIST_SUMMARY_CHARS),
                    lambda nos: _similar_map(tx, proj["id"], nos), build, project=proj,
                    board_tags=lambda nos: _board_tags_map(tx, proj["id"], nos, now))
    board.renew_caller_leases()
    return page


# --------------------------------------------------------------------------- search


def search(project: str, query: str, *, kind: str | None = None, type: str | None = None,
           niche: str | None = None, status: str | None = None,
           include_superseded: bool = False, limit: int = 10) -> SearchResult:
    """The items most relevant to ``query`` (summary, and body at half weight), any
    status unless filtered. ``niche`` scopes like context(): that niche, its parents and
    project-wide. With ``include_superseded``, old versions are hits too, marked
    'old version'; their item reference names the item as it is now."""
    query = hygiene.clean_query(query)
    kind, type, niche, status = (hygiene.given(v) for v in (kind, type, niche, status))
    if not query or not query.strip():
        raise InvalidInput("search needs a query; use list() to see everything")
    limit = max(1, min(int(limit), MAX_SEARCH))
    named, _ = _statuses(status)  # nothing asked (or 'all'): every status
    with get_store().read() as tx:
        now = tx.now()
        proj = require_project_row(tx, project)
        types = _types(tx, proj["id"], kind=kind, type=type)
        niche_ids = None
        if niche:
            require_niche_row(tx, proj["id"], niche)
            niche_ids = resolve_scope_niche_ids(tx, proj["id"], niche)
        hits = tx.text_search(proj["id"], niche_ids, list(types), query, limit + 1,
                              include_superseded=include_superseded,
                              statuses=sorted(named) if named is not None else None)
        rows = tx.hydrate([h.memory_id for h in hits])
        found = [rows[h.memory_id] for h in hits if h.memory_id in rows]
        similar = _similar_map(tx, proj["id"], [r["item_no"] for r in found[:limit]])
    entries = [_entry(r, now, similar.get(r["item_no"]) if r["live"] else None)
               for r in found[:limit]]
    res = SearchResult(project=proj["slug"], query=query, returned=len(entries),
                       more=len(found) > limit, format=FORMAT,
                       items=[line(e) for e in entries], entries=entries)
    board.renew_caller_leases()
    return res


# --------------------------------------------------------------------------- get

# How a link reads from the item at its far end.
_INCOMING = {"merged_into": "merged_from", "supersedes": "superseded_by",
             "possible_dup": "possible_dup", "relates": "relates"}


def _merged_text(versions: list, label: str) -> list[tuple]:
    """A merged item's versions as history rows: each wording once, with its body only
    where the body changed ("" where it was cleared, None where it is unchanged). A
    merged item has no status or fields of its own any more, so a version that changed
    only those says nothing, and a body carried over to every version would repeat up to
    16,000 characters per version."""
    rows, last_text, last_body = [], None, None
    for v in versions:
        if (v["content"], v["body"]) == (last_text, last_body):
            continue
        changed = v["body"] != last_body
        rows.append((v, label, (v["body"] or "") if changed else None))
        last_text, last_body = v["content"], v["body"]
    return rows


def _detail(tx: ReadTx, target: refs.Resolved, history: bool) -> ItemDetail:
    head, n = target.head, target.item_no
    pid = head["project_id"]
    trow = tx.type_by_id(head["type_id"])
    versions = tx.item_versions(pid, n)
    links: dict[str, list[str]] = {}
    seen: dict[int, int | None] = {}
    for link in tx.links_of(pid, [n]):
        outgoing = link["from_item"] == n
        other, other_live = ((link["to_item"], link["to_live"]) if outgoing
                             else (link["from_item"], link["from_live"]))
        name = link["kind"] if outgoing else _INCOMING.get(link["kind"], link["kind"])
        if name in ("possible_dup", "relates"):
            # a candidate or relation now lives on in what it was merged into; a
            # forgotten one is noise (a merge into this item stays, as history)
            other = _live_end(tx, pid, other, other_live, seen)
        if other is None or other == n:
            continue
        refs_list = links.setdefault(name, [])
        if target.label(other) not in refs_list:
            refs_list.append(target.label(other))
    touched = max(head["recorded_at"], head["last_touched_at"] or head["recorded_at"])
    fields = dict(head["fields"] or {})
    story = None
    if history:
        # The item's own versions and the text of every item merged into it (a merge
        # promises that text stays in the target's history), together in date order.
        # Forgetting a merged item unlinks it, which takes its text out of here too.
        rows = [(v, None, None) for v in versions]
        for merged in refs.merged_in(tx, pid, n):
            rows += _merged_text(tx.item_versions(pid, merged), target.label(merged))
        rows.sort(key=lambda r: (r[0]["recorded_at"], r[0]["id"]))
        story = [VersionInfo(id=v["id"], summary=v["content"], status=v["status"],
                             by=v["created_by"], origin=v["origin"], client=v["client"],
                             agent=v.get("agent"), recorded_at=v["recorded_at"],
                             live=v["expired_at"] is None, merged_from=label, body=body)
                 for v, label, body in rows]
    proj_slug = tx.project_by_id(pid)["slug"]
    niche_path = tx.niche_path(head["niche_id"]) if head["niche_id"] else None
    now = tx.now()
    board_item = board.detail_for_item(
        tx, pid, proj_slug, head, trow, niche_path, now,
        qualified=target.project is not None,
    )
    item_handoffs = notes.notes_for_item(
        tx, pid, head["item_no"], now,
        qualified=target.project is not None,
    )
    return ItemDetail(
        item=target.label(n), id=head["id"], project=proj_slug,
        type=trow["slug"], kind=trow["kind"],
        niche=niche_path,
        status=head["status"], origin=head["origin"], created_by=head["created_by"],
        client=head["client"], agent=head.get("agent"), summary=head["content"], body=head["body"], fields=fields,
        roi=kinds.roi(fields), metadata=dict(head["metadata"] or {}), key=head["subject"],
        external_id=head["external_id"], created_at=versions[0]["recorded_at"],
        updated_at=head["recorded_at"], touched_at=touched, versions=len(versions),
        followed_to=target.followed_to, links=links, board=board_item,
        handoffs=item_handoffs, history=story,
    )


def _get_tokens(result: GetResult) -> int:
    return estimate_tokens(render.get(result))


def _version_key(v: VersionInfo) -> tuple[int, str]:
    return int(v.recorded_at.timestamp() * 1_000_000), v.id


def _fit_history(d: ItemDetail, budget: int, errors: list, rest: list[str],
                 fingerprint: str, before: tuple | None) -> ItemDetail:
    """The item with the newest history versions that fit ``budget`` (at least one, so
    a history always advances), the older ones counted and reachable by a cursor.
    ``before`` continues an earlier answer: only versions older than its last one.

    Versions are never rewritten, so a new one only joins the newest end, which a cursor
    has already passed. An item merged in (or withdrawn) between answers changes older
    parts too, so a cursor carries the merged items it was made with, and a different
    set refuses it: the history is read again from the start, never with a gap."""
    rows = list(d.history or [])
    # by item number: the label depends on how the caller named the item ("#3", "p#3")
    numbers = sorted({int(v.merged_from.rsplit("#", 1)[-1]) for v in rows if v.merged_from})
    merged = hashlib.sha1(",".join(map(str, numbers)).encode()).hexdigest()[:12]
    if before is not None:
        try:
            at, version_id, made_with = before
            if made_with != merged:
                raise InvalidInput("this item's history changed since the cursor was made (an "
                                   "item was merged into it or withdrawn); read it again "
                                   "without the cursor")
            rows = [v for v in rows if _version_key(v) < (at, version_id)]
        except (TypeError, ValueError) as e:
            raise InvalidInput("cursor is not one this server returned; start again without it") from e

    def trial(k: int) -> ItemDetail:
        kept = rows[len(rows) - k:] if k else []
        omitted = len(rows) - k
        return d.model_copy(update={
            "history": kept, "history_omitted": omitted, "continued": before is not None,
            "history_cursor": (_encode_cursor(fingerprint, (*_version_key(kept[0]), merged), 0)
                               if omitted and kept else None)})

    def fits(k: int) -> bool:
        return _get_tokens(GetResult(items=[trial(k)], errors=errors, not_shown=rest)) <= budget

    if not rows or fits(len(rows)):
        return trial(len(rows))
    best, lo, hi = 1, 2, len(rows) - 1
    while lo <= hi:
        mid = (lo + hi) // 2
        if fits(mid):
            best, lo = mid, mid + 1
        else:
            hi = mid - 1
    return trial(best)


def get(items: list[str], *, project: str | None = None, history: bool = False,
        budget: int | None = None, cursor: str | None = None) -> GetResult:
    """Full items: body, fields, status, provenance, links, and with ``history`` every
    version, including those of the items merged into it (marked ``merged_from``).
    ``#n`` needs ``project``; any version id works alone. An item merged into another
    returns that one (``followed_to``). A reference that can't be resolved is reported
    in ``errors`` without failing the others.

    The answer fits ``budget`` tokens (default ``DEFAULT_GET_TOKENS``), measured on the
    text an agent reads: a client caps what one tool result may hold, and an answer
    past it is cut or moved out of the agent's sight. Items are never cut: those that
    don't fit are named in ``not_shown``, in the order asked, to read with another
    get. The first item is always shown; when its history alone is too long, its
    newest versions are, and ``cursor`` (that item alone, history=true) continues with
    the older ones."""
    if isinstance(items, str):
        items = [items]
    if not items:
        raise InvalidInput("pass at least one item reference")
    if len(items) > MAX_GET:
        raise InvalidInput(f"at most {MAX_GET} items per call")
    cursor = hygiene.given(cursor)
    if cursor is not None and (len(items) != 1 or not history):
        raise InvalidInput("a cursor continues one item's history: pass that item alone, "
                           "with history=true")
    limit = _budget(budget, DEFAULT_GET_TOKENS, MAX_GET_TOKENS)
    found: list[tuple[str, ItemDetail]] = []
    errors: list[dict[str, str]] = []
    with get_store().read() as tx:
        project_id = require_project_row(tx, project)["id"] if project else None
        for ref in items:
            try:
                target = refs.resolve(tx, ref, project_id=project_id)
                found.append((str(ref), _detail(tx, target, history)))
            except MemError as e:
                errors.append({"ref": str(ref), "error": str(e)})
    result = GetResult(errors=errors)
    if not found:
        return result
    first_ref, first = found[0]
    if history:
        # the cursor is bound to the item it was made for, whatever reference names it
        fingerprint = _fingerprint(history_of=f"{first.project}#{first.item.split('#')[-1]}")
        before = _decode_cursor(cursor, fingerprint)[0] if cursor else None
        first = _fit_history(first, limit, errors, [r for r, _ in found[1:]], fingerprint,
                             before)
    result.items.append(first)
    for i, (ref, d) in enumerate(found[1:], 1):
        rest = [r for r, _ in found[i + 1:]]
        if _get_tokens(GetResult(items=result.items + [d], errors=errors, not_shown=rest)) > limit:
            result.not_shown = [r for r, _ in found[i:]]
            break
        result.items.append(d)
    board.renew_caller_leases()
    return result
