"""Keyset paging in the store: every list and ranking page is read in SQL, in exactly
the order the core's cursor keys describe, and stays complete under writes.

The expected order is computed here from stored rows (SQL) by a reference written for
this test, never by the code under test. Times are set in the past, so nothing counts as
changed since a listing began unless the test changes it.
"""

from __future__ import annotations

import base64
import json
import uuid
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from psycopg.types.json import Json

from mayinsa.core import kinds, service
from mayinsa.core.errors import InvalidInput, MemError
from mayinsa.identity import Caller, acting_as
from tests.scenarios.generators import ideas, notes
from tests.sql import fetch_all, tx

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_FINISHED = kinds.FINISHED_STATUSES


@pytest.fixture()
def p(project):
    service.create_type(project, "idea", kind="item")
    service.create_type(project, "bet", kind="item",  # the default preset has no typed field
                        content_schema={"typed_fields": {"reach": {"min": -5, "max": 100}}})
    service.create_type(project, "note", kind="note")
    service.create_type(project, "rule", kind="rule", subject_keys=["topic"])
    # '-' sorts before '/' byte by byte, after it in most locales
    for path in ("gtm", "gtm/reddit", "gtm-x"):
        service.create_niche(project, path)
    return project


def _micro(at: datetime) -> int:
    return (at - _EPOCH) // timedelta(microseconds=1)


def _corpus(project: str, n: int = 150) -> None:
    """``n`` live entries across kinds, niches and statuses, with ROI ties (4 = 2*2/1 =
    4*2/2 = 1*4/1), unscored and partly scored items, a typed field, and touch times
    that tie in groups, all in the past."""
    texts = notes(n, seed=71, words=8)
    niches = [None, "gtm", "gtm/reddit", "gtm-x"]
    scores = [{"impact": 2, "effort": 1, "confidence": 2}, {"impact": 4, "effort": 2, "confidence": 2},
              {"impact": 1, "effort": 1, "confidence": 4}, {"impact": 5, "effort": 3, "confidence": 1},
              {"impact": 3, "effort": 2, "confidence": 1}, {"impact": 3}, None]
    statuses = ["open", "active", "parked", "done", "dropped", None]
    # '-' sorts before 'a' byte by byte (COLLATE "C" / BINARY), after it in many locales
    agents = [None, "bot-a", "bota", "support-bot"]
    for i, text in enumerate(texts):
        kind = i % 5
        if kind == 3:
            type_, fields, status, metadata = "note", None, None, None
        elif kind == 4 and i % 3 == 0:
            type_, fields, status, metadata = "rule", None, None, {"topic": f"t{i}"}
        else:
            type_ = "bet" if i % 2 else "idea"
            fields = dict(scores[i % len(scores)] or {})
            if type_ == "bet" and i % 4:
                fields["reach"] = (i * 7) % 11 - 3  # ties, a zero, negatives
            fields = fields or None
            status, metadata = statuses[i % len(statuses)], None
        agent = agents[i % len(agents)]
        with acting_as(Caller(actor="test", agent=agent)):
            r = service.remember(project=project, niche=niches[i % 4], type=type_, content=text,
                                 fields=fields, metadata=metadata)
            assert r.status.value == "stored", r.reason
            if status not in (None, "open"):
                service.update(r.item, project=project, status=status)
    base = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
    rows = fetch_all("SELECT m.id::text AS id, m.item_no FROM fg_memories m JOIN fg_projects x "
                     "ON x.id = m.project_id WHERE x.slug = %s AND m.expired_at IS NULL",
                     (project,))
    with tx() as cur:
        for r in rows:
            n_ = r["item_no"]
            saved = base + timedelta(minutes=n_ // 4)  # four items to a minute
            touched = saved + timedelta(hours=n_ % 3) if n_ % 5 == 0 else None
            cur.execute("UPDATE fg_memories SET recorded_at = %s, last_touched_at = %s "
                        "WHERE id = %s", (saved, touched, r["id"]))


def _rows(project: str) -> list[dict]:
    return fetch_all(
        "SELECT m.item_no, t.slug AS type, t.kind, m.status, n.slug AS niche, m.agent, m.fields, "
        "m.recorded_at, m.last_touched_at FROM fg_memories m "
        "JOIN fg_projects x ON x.id = m.project_id JOIN fg_types t ON t.id = m.type_id "
        "LEFT JOIN fg_niches n ON n.id = m.niche_id "
        "WHERE x.slug = %s AND m.expired_at IS NULL AND m.tier = 'active'", (project,))


def _score(fields: dict | None, field: str | None) -> float | None:
    f = fields or {}

    def whole(v):
        return isinstance(v, int) and not isinstance(v, bool)

    if field is None:
        i, e, c = (f.get(k) for k in ("impact", "effort", "confidence"))
        return i * c / e if whole(i) and whole(e) and whole(c) and e > 0 else None
    v = f.get(field)
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _expected(rows: list[dict], sort: str, group_by: str | None = None,
              field: str | None = None) -> list[int]:
    def key(r):
        touched = max(r["recorded_at"], r["last_touched_at"] or r["recorded_at"])
        if sort == "newest":
            k: tuple = (-r["item_no"],)
        elif sort == "oldest":
            k = (r["item_no"],)
        elif sort == "touched":
            k = (-_micro(touched), -r["item_no"])
        else:
            s = _score(r["fields"], field)
            k = (s is None, -(s or 0.0), r["item_no"])
        if group_by:
            k = ((r["niche" if group_by == "area" else group_by] or ""),) + k
        return k
    return [r["item_no"] for r in sorted(rows, key=key)]


def _walk(fn, **kw) -> tuple[list[int], list]:
    pages = [fn(**kw)]
    for _ in range(400):
        if not pages[-1].next_cursor:
            break
        pages.append(fn(**kw, cursor=pages[-1].next_cursor))
    else:
        pytest.fail("the listing never ended")
    return [e.item_no for pg in pages for e in pg.entries], pages


def test_every_page_comes_in_the_order_its_cursor_describes(p):
    _corpus(p)
    rows = _rows(p)
    for status, kept in ((None, [r for r in rows if r["status"] not in _FINISHED]),
                         ("all", rows)):
        for sort in ("newest", "oldest", "touched"):
            for group_by in (None, "type", "kind", "status", "area", "agent"):
                what = (status, sort, group_by)
                expected = _expected(kept, sort, group_by)
                served, pages = _walk(service.list_items, project=p, sort=sort,
                                      group_by=group_by, status=status, budget=500)
                assert served == expected, what
                assert {pg.total for pg in pages} == {len(expected)}, what
                assert len(pages) > 5, what
                assert not any(e.changed for pg in pages for e in pg.entries), what
                # one page of more rows than the store reads at once
                whole = service.list_items(p, sort=sort, group_by=group_by, status=status,
                                           budget=20000)
                assert [e.item_no for e in whole.entries] == expected, what
                assert whole.next_cursor is None, what


def test_every_ranked_page_comes_in_score_order(p):
    _corpus(p)
    rows = [r for r in _rows(p) if r["kind"] == "item"]
    for by in ("roi", "reach"):
        field = None if by == "roi" else by
        for status, kept in ((None, [r for r in rows if r["status"] not in _FINISHED]),
                             ("all", rows)):
            what = (by, status)
            expected = _expected(kept, "score", field=field)
            served, pages = _walk(service.rank, project=p, by=by, status=status, budget=500)
            assert served == expected, what
            scored = sum(1 for r in kept if _score(r["fields"], field) is not None)
            assert {(pg.total, pg.scored, pg.unscored) for pg in pages} == {
                (len(expected), scored, len(expected) - scored)}, what
            assert 0 < scored < len(expected), what
            whole = service.rank(p, by=by, status=status, budget=20000)
            assert [e.item_no for e in whole.entries] == expected, what


def test_items_tied_to_the_microsecond_are_never_skipped_at_a_page_edge(p):
    """A page can end inside a run of items touched at the same instant (a transaction
    stamps every row it writes with one time). The cursor must name that instant
    exactly, and the item number decides within it."""
    at = datetime(2026, 3, 1, 12, 0, 0, 123457, tzinfo=UTC)
    texts = notes(14, seed=73, words=40)
    made = [int(service.remember(project=p, niche=None, type="idea", content=t).item[1:])
            for t in texts]
    with tx() as cur:
        cur.execute("UPDATE fg_memories SET recorded_at = %s WHERE project_id = "
                    "(SELECT id FROM fg_projects WHERE slug = %s)", (at, p))
    served, pages = _walk(service.list_items, project=p, sort="touched", budget=500)
    assert served == sorted(made, reverse=True)  # one instant: by number, newest first
    assert len(pages) >= 3  # page edges fall inside the tie


def test_items_changed_mid_listing_come_last_in_number_order_across_pages(p):
    _corpus(p, n=90)
    rows = _rows(p)
    listed = [r for r in rows if r["status"] not in _FINISHED]
    expected = _expected(listed, "oldest")
    first = service.list_items(p, sort="oldest", budget=500)
    served = [e.item_no for e in first.entries]
    assert served == expected[:len(served)]
    # change items already served and items still to come, more than a page of them
    changed = sorted(r["item_no"] for r in listed if r["kind"] == "item" and r["item_no"] % 3 == 0)
    assert any(n in served for n in changed) and any(n not in served for n in changed)
    for n in changed:
        service.update(f"#{n}", project=p, fields={"impact": 1, "effort": 1, "confidence": 1})
    pages = [first]
    for _ in range(200):
        if not pages[-1].next_cursor:
            break
        pages.append(service.list_items(p, sort="oldest", budget=500,
                                        cursor=pages[-1].next_cursor))
    else:
        pytest.fail("the listing never ended")
    rest = [e for pg in pages[1:] for e in pg.entries]
    marked = [e.changed for e in rest]
    assert marked == sorted(marked)  # every changed item after every other one
    assert [e.item_no for e in rest if e.changed] == changed  # once each, by number
    assert ([e.item_no for e in rest if not e.changed]
            == [n for n in expected[len(served):] if n not in changed])
    assert sum(1 for pg in pages[1:] if any(e.changed for e in pg.entries)) > 1


@pytest.mark.postgres_only
def test_an_account_sees_a_write_that_was_still_open_when_its_listing_began():
    """A row carries the time its writer began. A listing that began in between has to know
    about that writer, also when it runs under an account's own row security."""
    from mayinsa.core import accounts, workspaces
    from mayinsa.db import system_tx
    from mayinsa.store import get_store
    from tests.conftest import _TEST_DB

    user = accounts.create_user(f"lister-{uuid.uuid4().hex[:10]}@example.com", "a long password 1",
                                email_verified=True)
    workspaces.provision_workspace(user["id"])
    try:
        with psycopg.connect(_TEST_DB) as writer:
            began = writer.execute("SELECT now()").fetchone()[0]  # its transaction stays open
            with acting_as(workspaces.caller(user["id"])), get_store().read() as read:
                assert read.now() > began
                assert read.listing_start() <= began
    finally:
        with system_tx() as cur:
            cur.execute("DELETE FROM fg_users WHERE id = %s", (user["id"],))


def test_counts_come_from_the_store_and_match_the_rows(p):
    _corpus(p, n=60)
    rows = _rows(p)
    service.create_type(p, "old", kind="item")
    for t in ideas(3, seed=74):
        service.remember(project=p, niche="gtm", type="old", content=t.text)
    with tx() as cur:
        cur.execute("UPDATE fg_types SET archived_at = now() WHERE slug = 'old' AND project_id = "
                    "(SELECT id FROM fg_projects WHERE slug = %s)", (p,))
    page = service.list_items(p, group_by="area", budget=500)
    kept = [r for r in rows if r["status"] not in _FINISHED]
    assert page.total == len(kept)
    hidden: dict[str, int] = {}
    for r in rows:
        if r["status"] in _FINISHED:
            hidden[r["status"]] = hidden.get(r["status"], 0) + 1
    assert page.hidden == hidden
    groups: dict[str, int] = {}
    for r in kept:
        groups[r["niche"] or "(no area)"] = groups.get(r["niche"] or "(no area)", 0) + 1
    assert page.groups == dict(sorted(groups.items(), key=lambda kv: (-kv[1], kv[0])))
    assert "3 item(s) in archived types" in page.note
    narrowed = service.list_items(p, niche="gtm", status="open,parked", budget=500)
    in_gtm = [r for r in rows  # the niche and what is under it, not gtm-x
              if r["niche"] in ("gtm", "gtm/reddit") and r["status"] in ("open", "parked")]
    assert narrowed.total == len(in_gtm) and narrowed.hidden is None


def test_a_duplicate_mark_does_not_depend_on_what_else_is_listed(p):
    idea = ideas(2, seed=9)
    a = service.remember(project=p, niche=None, type="idea", content=idea[0].text)
    b = service.remember(project=p, niche=None, type="idea", content=idea[0].reworded)
    c = service.remember(project=p, niche=None, type="idea", content=idea[1].text)
    assert [s.item for s in b.similar] == [a.item]
    service.update(b.item, project=p, merged_into=c.item)
    service.update(a.item, project=p, status="done")
    default = {e.item: e.similar for e in service.list_items(p).entries}
    everything = {e.item: e.similar for e in service.list_items(p, status="all").entries}
    assert default == {c.item: [a.item]}
    assert everything == {a.item: [c.item], c.item: [a.item]}


def _set_fields(project: str, item: str, fields: dict) -> None:
    with tx() as cur:
        cur.execute("UPDATE fg_memories SET fields = %s WHERE item_no = %s AND expired_at IS NULL "
                    "AND project_id = (SELECT id FROM fg_projects WHERE slug = %s)",
                    (Json(fields), int(item[1:]), project))


def test_only_whole_numbers_are_scores_on_both_stores(p):
    """Scores are validated on write, so these come only from a hand edit; a ranking and its counts must still agree on what is scored."""
    made = [service.remember(project=p, niche=None, type="idea", content=t.text).item
            for t in ideas(5, seed=76)]
    one = {"effort": 1, "confidence": 1}
    _set_fields(p, made[0], {"impact": True, **one})
    _set_fields(p, made[1], {"impact": "3", **one})
    _set_fields(p, made[2], {"impact": 2.0, **one})
    _set_fields(p, made[3], {"impact": 2, **one})
    ranked = service.rank(p)
    assert (ranked.scored, ranked.unscored) == (1, 4)
    assert [e.item for e in ranked.entries] == [made[3], made[0], made[1], made[2], made[4]]
    assert [e.roi for e in ranked.entries] == [2.0, None, None, None, None]


def test_a_score_time_without_a_zone_reads_as_utc(p):
    made = service.remember(project=p, niche=None, type="idea", content=ideas(1, seed=77)[0].text,
                            fields={"impact": 2, "effort": 1, "confidence": 3}).item
    long_ago = (datetime.now(UTC) - timedelta(days=45)).replace(tzinfo=None)
    _set_fields(p, made, {"impact": 2, "effort": 1, "confidence": 3,
                          "scored_at": long_ago.isoformat(timespec="seconds")})
    assert service.rank(p).stale_scores == 1


def _wide(k: int) -> str:
    """A summary of 200 distinct CJK characters (a token each): two lines fill a page at
    the smallest budget, and no two summaries are alike."""
    return "".join(chr(0x4E00 + k * 400 + j) for j in range(200))


def test_a_typed_field_is_bounded_where_floats_stay_exact(p):
    with pytest.raises(MemError, match="2\\^53"):
        service.create_type(p, "wide", kind="item",
                            content_schema={"typed_fields": {"reach": {"min": 0, "max": 2**60}}})
    # a type that is wider all the same (an import): values past the bound are refused on write
    service.create_type(p, "wide", kind="item",
                        content_schema={"typed_fields": {"reach": {"min": 0, "max": 100}}})
    with tx() as cur:
        cur.execute("UPDATE fg_types SET content_schema = %s WHERE slug = 'wide' AND project_id = "
                    "(SELECT id FROM fg_projects WHERE slug = %s)",
                    (Json({"typed_fields": {"reach": {"min": 0, "max": 2**60}}}), p))
    over = service.remember(project=p, niche=None, type="wide", content=_wide(9),
                            fields={"reach": 2**53 + 1})
    assert over.status.value == "rejected" and "reach" in over.reason


def test_values_past_float_precision_rank_in_the_cursors_order(p):
    """SQLite compares such whole numbers exactly, a float
    cursor can't, so every store ranks them as floats (2^53 and 2^53+1 tie)."""
    service.create_type(p, "wide", kind="item",
                        content_schema={"typed_fields": {"reach": {"min": 0, "max": 100}}})
    made = [service.remember(project=p, niche=None, type="wide", content=_wide(k)).item
            for k in range(3)]
    for item, value in zip(made, (2**53, 2**53 + 1, 2**54), strict=True):
        _set_fields(p, item, {"reach": value})
    served, pages = _walk(service.rank, project=p, by="reach", budget=500)
    assert served == [int(made[2][1:]), int(made[0][1:]), int(made[1][1:])]
    assert len(pages) >= 2


@pytest.mark.parametrize("raw", [b"[" * 40_000, b'{"k":' * 9_000], ids=["arrays", "objects"])
def test_a_deeply_nested_cursor_is_refused_in_words(p, raw):
    with pytest.raises(InvalidInput, match="cursor is not one this server returned"):
        service.list_items(p, cursor=base64.urlsafe_b64encode(raw).decode())


def test_an_oversized_cursor_is_refused_before_decoding(p):
    for t in notes(30, seed=75, words=40):
        service.remember(project=p, niche=None, type="idea", content=t)
    first = service.list_items(p, budget=500)
    padded = _recode(first.next_cursor, x="a" * 60_000)  # well formed, only too long
    with pytest.raises(InvalidInput, match="cursor is not one this server returned"):
        service.list_items(p, budget=500, cursor=padded)


def _recode(cursor: str, **changes) -> str:
    data = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    raw = json.dumps({**data, **changes}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


@pytest.mark.parametrize("sort, key", [
    ("newest", []), ("newest", [2, 5]), ("newest", [0]), ("newest", [0, "x"]),
    ("newest", [0, True]), ("newest", [False, 3]), ("newest", [0, 10**30]), ("newest", [1, 1.5]),
    ("newest", [1]), ("newest", "abc"), ("newest", {"a": 1}),
    ("touched", [0, -4 * 10**18, -1]), ("touched", [0, 10**17, -1]), ("touched", [0, "t", -1]),
    ("touched", [0, -(10**19), -1]),
    ("roi", [0, 0, float("nan"), 1]), ("roi", [0, 0, float("inf"), 1]),
    ("roi", [0, 2, -1.0, 1]), ("roi", [0, 0, "1", 1]), ("roi", [0, 0, -(10**400), 1]),
    ("newest_by_type", [0, "a\x00b", -1]), ("newest_by_type", [0, "\ud800", -1]),
    ("newest_by_type", [0, 5, -1]),
])
def test_a_forged_cursor_key_is_refused_in_words(p, sort, key):
    for t in notes(30, seed=75, words=40):
        service.remember(project=p, niche=None, type="idea", content=t)
    call = ({"fn": service.rank, "by": "roi"} if sort == "roi"
            else {"fn": service.list_items, "sort": sort.split("_")[0],
                  **({"group_by": "type"} if sort.endswith("type") else {})})
    fn = call.pop("fn")
    first = fn(project=p, budget=500, **call)
    assert first.next_cursor
    with pytest.raises(InvalidInput, match="cursor is not one this server returned"):
        fn(project=p, budget=500, cursor=_recode(first.next_cursor, k=key), **call)


@pytest.mark.parametrize("began", [10**30, -(10**18), float("inf"), "soon", "1", 1.5, True])
def test_a_forged_start_time_is_refused_in_words(p, began):
    for t in notes(30, seed=75, words=40):
        service.remember(project=p, niche=None, type="idea", content=t)
    first = service.list_items(p, budget=500)
    with pytest.raises(InvalidInput, match="cursor is not one this server returned"):
        service.list_items(p, budget=500, cursor=_recode(first.next_cursor, t=began))
