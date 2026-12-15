"""Withdrawing what was said, and listings that stay complete while the memory changes.

Forgetting is how a wrong or sensitive entry is withdrawn, so it must reach everything
that carries the text: old versions, and items merged into it. And a listing an agent is
paging through must serve every item that matches, including ones that arrive or change
under it.
"""

from __future__ import annotations

import pytest

from mayinsa.core import service
from mayinsa.core.errors import InvalidInput, NotFound
from tests.sql import fetch_all, fetch_one
from tests.scenarios.generators import ideas


@pytest.fixture()
def p(project):
    service.create_type(project, "idea", kind="item")
    service.create_type(project, "claims", kind="note")
    return project


def _save(project, type_, text, **kw):
    r = service.remember(project=project, niche=None, type=type_, content=text, **kw)
    assert r.status.value == "stored", r.reason
    return r


def _versions(project, item):
    return fetch_all("SELECT m.content FROM fg_memories m JOIN fg_projects p ON p.id = m.project_id "
                     "WHERE p.slug = %s AND m.item_no = %s", (project, int(item[1:])))


def _history(project, query):
    return [(e.item, e.summary) for e in
            service.search(project, query, include_superseded=True).entries]


# --------------------------------------------------------------------------- forgetting


def test_forgetting_an_item_withdraws_what_was_merged_into_it(p):
    leak = _save(p, "idea", "Rotate the staging key sk-test-secretvalue123 monthly.")
    keep = _save(p, "idea", "Rotate every staging credential on a monthly schedule.")
    service.update(leak.item, project=p, merged_into=keep.item)
    assert _history(p, "secretvalue123")  # merged text is the target's history...
    service.forget(keep.item, project=p)
    assert _history(p, "secretvalue123") == []  # ...and leaves with it
    got = service.get_items([leak.item], project=p)
    assert got.items == [] and "since forgotten" in got.errors[0]["error"]


def test_a_hard_delete_purges_what_was_merged_into_it(p):
    leak = _save(p, "claims", "Customer acme-secret-ltd is leaving in March.")
    keep = _save(p, "claims", "One enterprise customer plans to leave in Q1.")
    service.update(leak.item, project=p, merged_into=keep.item)
    out = service.forget(keep.item, project=p, force=True)
    assert out["deleted"] is True and out["versions"] == 2
    assert _versions(p, leak.item) == [] and _versions(p, keep.item) == []
    assert service.find_claims(p, "acme-secret-ltd leaving").claims == []


def test_a_merged_item_can_itself_be_withdrawn_or_purged(p):
    a = _save(p, "idea", "Publish the zygomorph benchmark as a Reddit data post.")
    b = _save(p, "idea", "Publish the quarterly benchmark as a LinkedIn carousel.")
    service.update(a.item, project=p, merged_into=b.item)
    assert service.forget(a.item, project=p)["forgotten"] is True
    assert _history(p, "zygomorph") == []
    assert fetch_one("SELECT count(*) AS n FROM fg_links l JOIN fg_projects p ON p.id = "
                     "l.project_id WHERE p.slug = %s AND l.kind = 'merged_into'", (p,))["n"] == 0
    assert service.forget(a.item, project=p, force=True)["deleted"] is True
    assert _versions(p, a.item) == [] and len(_versions(p, b.item)) == 1


def test_a_purge_leaves_no_text_in_the_similarity_caches(p):
    """Scoring keeps texts' trigrams in memory (keyed by digest, never by the text); a
    hard delete empties those caches, so a secret purged from the store leaves no
    fragment in the running process either."""
    from mayinsa.core import trigram

    secret = _save(p, "idea", "The staging API key is zx-91-quokka-delta, rotate it monthly.")
    _save(p, "idea", "A staging API key rotation reminder for the quokka service.")  # scored
    assert trigram._lines._held or trigram._queries._held
    service.forget(secret.item, project=p, force=True)
    assert not trigram._lines._held and not trigram._queries._held


def test_an_already_forgotten_item_can_still_be_purged(p):
    oops = _save(p, "idea", "Share the admin password hunter2-zebra with the contractor.")
    service.forget(oops.item, project=p)
    with pytest.raises(NotFound, match="was forgotten"):
        service.forget(oops.item, project=p)  # nothing left to do softly
    assert service.forget(oops.item, project=p, force=True)["versions"] == 1
    assert _versions(p, oops.item) == []


def test_a_merge_keeps_the_merged_text_in_the_targets_history(p):
    """Merging says the merged text "stays in the target's history"; get(history) is
    where an agent looks, so it must be there, whole, with its body, through a chain of
    merges, and leave again when the merged item is withdrawn or purged."""
    from mayinsa.core import render

    long = ("Publish the narwhal-index as a monthly Reddit data post: one chart, the method in "
            "the first comment, the raw table linked from the blog, posted from u/startages on "
            "the first Tuesday of each month so the series builds a recognisable cadence.")
    why = "Why: one-off data posts got 3x the saves of opinion posts.\nReopen if mods object."
    a = _save(p, "idea", long, body=why)
    c = _save(p, "idea", "Track the narwhal-index in a public Google Sheet for journalists.")
    b = _save(p, "idea", "Run a recurring original-data series on owned channels.")
    service.update(c.item, project=p, merged_into=a.item)
    service.update(a.item, project=p, merged_into=b.item)  # c now points at b too

    def history():
        d = service.get_items([b.item], project=p, history=True).items[0]
        return d, [(v.merged_from, v.summary, v.body) for v in d.history]

    d, rows = history()
    assert rows == [(a.item, long, why),
                    (c.item, "Track the narwhal-index in a public Google Sheet for journalists.", None),
                    (None, "Run a recurring original-data series on owned channels.", None)]
    assert d.versions == 1  # the count is the item's own versions
    shown = render.get(service.get_items([b.item], project=p, history=True))
    assert f"merged from {a.item}: {long}" in shown and "    Reopen if mods object." in shown

    service.forget(c.item, project=p)  # withdrawing a merged item takes its text out
    assert [r[0] for r in history()[1]] == [a.item, None]
    service.forget(a.item, project=p, force=True)  # and a purge leaves nothing behind
    d, rows = history()
    assert rows == [(None, "Run a recurring original-data series on owned channels.", None)]
    assert "narwhal" not in render.get(service.get_items([b.item], project=p, history=True))


def test_a_merged_items_repeats_are_not_shown_twice(p):
    """A merged item has no status of its own any more, and its body carries over to
    every version: status-only versions would repeat the same line and the same body
    (up to 16,000 characters each). Each wording appears once, a body where it changed."""
    from mayinsa.core import render

    body = " ".join(["Why: the walrus test tripled replies."] * 100)
    a = _save(p, "idea", "Offer the walrus referral bonus to every agency partner.", body=body)
    for status in ("active", "parked", "active"):
        service.update(a.item, project=p, status=status)
    service.update(a.item, project=p, content="Offer the walrus referral bonus to agencies.")
    b = _save(p, "idea", "Run a referral programme for agency partners.")
    service.update(a.item, project=p, merged_into=b.item)

    d = service.get_items([b.item], project=p, history=True).items[0]
    assert [(v.merged_from, v.summary, v.body) for v in d.history if v.merged_from] == [
        (a.item, "Offer the walrus referral bonus to every agency partner.", body),
        (a.item, "Offer the walrus referral bonus to agencies.", None)]  # same body: not again
    assert render.get(service.get_items([b.item], project=p, history=True)).count(body) == 1


def test_confirming_a_proposal_keeps_what_was_merged_into_it(p):
    """The user restating an agent's proposal merges it into the rule it was proposed
    against. Whatever had been merged into the proposal must follow it to the rule:
    readable in the rule's history, and purged with the rule."""
    service.create_type(p, "rule", kind="rule", subject_keys=["topic"])
    mine = _save(p, "rule", "Reddit posts go out on Tuesdays.", metadata={"topic": "post day"})
    proposal = _save(p, "rule", "Reddit posts go out on Wednesdays.",
                     metadata={"topic": "post day"}, origin="agent")
    stray = _save(p, "rule", "Reddit data posts go out midweek, quokka-tested.",
                  metadata={"topic": "data post day"}, origin="agent")
    service.update(stray.item, project=p, merged_into=proposal.item)
    confirmed = service.remember(project=p, niche=None, type="rule",
                                 content="Reddit posts go out on Wednesdays.")
    assert confirmed.status.value == "updated" and confirmed.item == mine.item
    assert fetch_all("SELECT l.from_item, l.to_item FROM fg_links l JOIN fg_projects p "
                     "ON p.id = l.project_id WHERE p.slug = %s AND l.kind = 'merged_into' "
                     "ORDER BY 1", (p,)) == [
        {"from_item": int(proposal.item[1:]), "to_item": int(mine.item[1:])},
        {"from_item": int(stray.item[1:]), "to_item": int(mine.item[1:])}]
    history = service.get_items([mine.item], project=p, history=True).items[0].history
    assert stray.item in {v.merged_from for v in history}
    service.forget(mine.item, project=p, force=True)
    assert _versions(p, stray.item) == [] and _history(p, "quokka") == []


def test_a_forgotten_item_purged_later_takes_what_was_merged_into_it(p):
    """Forget first, hard-delete later (the secret noticed a day late): the purge must
    still reach the text merged into it, and leave no link behind."""
    leak = _save(p, "idea", "Rotate the staging key sk-test-latepurge987 monthly.")
    keep = _save(p, "idea", "Rotate every staging credential on a monthly schedule.")
    service.update(leak.item, project=p, merged_into=keep.item)
    service.forget(keep.item, project=p)
    out = service.forget(keep.item, project=p, force=True)
    assert out["deleted"] is True and out["versions"] == 2
    assert _versions(p, leak.item) == [] and _versions(p, keep.item) == []
    assert fetch_one("SELECT count(*) AS n FROM fg_links l JOIN fg_projects p ON p.id = "
                     "l.project_id WHERE p.slug = %s", (p,))["n"] == 0


def _merge_chain(p):
    """Three ideas with the chain an older confirmation left: c merged into b, which went
    into a (a merge now always points at the final item)."""
    from tests.sql import tx

    a, b, c = (_save(p, "idea", t) for t in (
        "Host a monthly AMA in r/AcmeApp with the founder.",
        "Answer questions live in our own subreddit every month, ibex-themed.",
        "Run founder office hours in the subreddit."))
    service.update(b.item, project=p, merged_into=a.item)
    service.update(c.item, project=p, merged_into=a.item)
    with tx() as cur:
        cur.execute("UPDATE fg_links SET to_item = %s WHERE from_item = %s "
                    "AND project_id = (SELECT id FROM fg_projects WHERE slug = %s)",
                    (int(b.item[1:]), int(c.item[1:]), p))
    return a, b, c


def test_a_merge_chain_left_by_older_data_is_followed(p):
    """Before this release, confirming a proposal could leave a merge pointing at another
    merged item (a Postgres database holds them until its post-deploy step re-points
    them; an export carries them anywhere). Reads and purges follow such a chain."""
    from tests.sql import tx

    a, b, c = _merge_chain(p)
    detail = service.get_items([a.item], project=p, history=True).items[0]
    assert {v.merged_from for v in detail.history} == {b.item, c.item, None}

    # and a purge reaches a chain
    d = _save(p, "idea", "Publish the ibex-index of founder questions.")
    e = _save(p, "idea", "Collect founder questions in a running list.")
    service.update(d.item, project=p, merged_into=a.item)
    with tx() as cur:
        cur.execute("INSERT INTO fg_links (project_id, from_item, to_item, kind) SELECT "
                    "id, %s, %s, 'merged_into' FROM fg_projects WHERE slug = %s",
                    (int(e.item[1:]), int(d.item[1:]), p))
    service.forget(e.item, project=p)  # e's own text is history only through the chain
    service.forget(a.item, project=p, force=True)
    for gone in (a, b, c, d, e):
        assert _versions(p, gone.item) == []


@pytest.mark.postgres_only  # the dashboard and the Postgres post-deploy step
def test_a_merge_chain_left_by_older_data_is_flattened(p):
    """The dashboard's history follows a chain too, and the post-deploy step re-points it,
    audited; before it does, a purge already reaches the whole chain."""
    from tests.sql import tx
    from mayinsa.migrations.post_deploy import MigrationContext
    from mayinsa.migrations.post_deploy import m2026_10_10_flatten_merge_chains as flatten

    a, b, c = _merge_chain(p)
    detail = service.get_items([a.item], project=p, history=True).items[0]
    assert {v.merged_from for v in detail.history} == {b.item, c.item, None}
    from mayinsa.core import browser  # the dashboard's history follows it too

    assert {r["merged_from"] for r in browser.history(detail.id)} == {
        int(b.item[1:]), int(c.item[1:]), None}

    from mayinsa.post_deploy import _connect

    with _connect() as conn:
        with pytest.raises(AssertionError, match="still point at a merged item"):
            flatten.verify(MigrationContext(conn))  # a chain is there: verify must see it
        assert flatten.forward(MigrationContext(conn)).startswith("1 merge link(s)")
        flatten.verify(MigrationContext(conn))
        assert flatten.forward(MigrationContext(conn)).startswith("0 merge link(s)")
        conn.commit()
    assert fetch_all("SELECT l.from_item, l.to_item FROM fg_links l JOIN fg_projects p "
                     "ON p.id = l.project_id WHERE p.slug = %s AND l.kind = 'merged_into' "
                     "ORDER BY 1", (p,)) == [
        {"from_item": int(b.item[1:]), "to_item": int(a.item[1:])},
        {"from_item": int(c.item[1:]), "to_item": int(a.item[1:])}]
    moved = fetch_one("SELECT actor, detail FROM fg_audit_log WHERE action = 'repoint_merge' "
                      "AND memory_id = %s", (c.id,))
    assert moved["actor"] == "system:post-deploy" and (
        moved["detail"]["was_into"], moved["detail"]["now_into"]) == (int(b.item[1:]),
                                                                      int(a.item[1:]))

    # and a purge reaches a chain even before it is flattened
    d = _save(p, "idea", "Publish the ibex-index of founder questions.")
    e = _save(p, "idea", "Collect founder questions in a running list.")
    service.update(d.item, project=p, merged_into=a.item)
    with tx() as cur:
        cur.execute("INSERT INTO fg_links (project_id, from_item, to_item, kind) SELECT "
                    "id, %s, %s, 'merged_into' FROM fg_projects WHERE slug = %s",
                    (int(e.item[1:]), int(d.item[1:]), p))
    service.forget(e.item, project=p)  # e's own text is history only through the chain
    service.forget(a.item, project=p, force=True)
    for gone in (a, b, c, d, e):
        assert _versions(p, gone.item) == []


def test_merges_point_straight_at_the_final_item(p):
    a, b, c = (_save(p, "idea", t) for t in (
        "Run a weekly quokka-themed office hours on Discord.",
        "Run weekly community office hours on Discord.",
        "Run community office hours every week on Discord and record them."))
    service.update(a.item, project=p, merged_into=b.item)
    service.update(b.item, project=p, merged_into=c.item)
    assert service.get_items([a.item], project=p).items[0].item == c.item
    assert service.get_items([c.item], project=p).items[0].links == {
        "merged_from": sorted([a.item, b.item], key=lambda r: int(r[1:]))}
    assert [h[0] for h in _history(p, "quokka")] == [a.item]  # c lives, so a is history
    service.forget(c.item, project=p)
    assert _history(p, "quokka") == []


# --------------------------------------------------------------------------- references


def test_a_global_rules_version_id_from_a_pack_works_in_that_project(p, global_items):
    pref = service.remember(project="global", niche=None, type="preference",
                            metadata={"aspect": "pack-id-test"}, content="Prefer short emails.")
    n = fetch_one("SELECT item_no FROM fg_memories WHERE id = %s", (pref.id,))["item_no"]
    global_items.append(n)
    shown = next(i for i in service.context(p).pinned if i.id == pref.id)
    got = service.get_items([shown.id], project=p)
    assert [d.item for d in got.items] == [f"global#{n}"] and got.errors == []
    r = service.update(shown.id, project=p, content="Prefer short, direct emails.")
    assert r.item == f"global#{n}"
    # a version from any other project is still refused in this frame
    service.create_project(f"{p}-other")
    try:
        service.create_type(f"{p}-other", "idea", kind="item")
        other = service.remember(project=f"{p}-other", niche=None, type="idea",
                                 content=ideas(1, seed=81)[0].text)
        with pytest.raises(NotFound, match="in this project"):
            service.update(other.id, project=p, content="Not here.")
    finally:
        from tests.sql import tx
        with tx() as cur:
            cur.execute("DELETE FROM fg_projects WHERE slug = %s", (f"{p}-other",))


# --------------------------------------------------------------------------- listings


@pytest.mark.parametrize("sort", ["newest", "oldest", "touched", "roi"])
def test_items_that_arrive_or_reopen_mid_listing_are_still_served(p, sort):
    pool = ideas(24, seed=82)
    saved = [_save(p, "idea", i.text).item for i in pool[:20]]
    service.update(saved[7], project=p, status="done")
    first = service.list_items(p, kind="item", sort=sort, budget=500)
    assert first.next_cursor
    new = _save(p, "idea", pool[20].text).item
    service.update(saved[7], project=p, status="open")  # reopened: joins the listing
    seen, changed, cursor = [e.item for e in first.entries], [], first.next_cursor
    while cursor:
        page = service.list_items(p, kind="item", sort=sort, budget=500, cursor=cursor)
        seen += [e.item for e in page.entries]
        changed += [e.item for e in page.entries if e.changed]
        cursor = page.next_cursor
    assert set(seen) == set(saved) | {new}
    assert {new, saved[7]} <= set(changed)
    assert page.total == 21


def test_a_forged_cursor_is_refused_not_a_crash(p):
    import base64
    import json

    for t in ideas(30, seed=83):
        _save(p, "idea", t.text)
    good = service.list_items(p, budget=500).next_cursor
    data = json.loads(base64.urlsafe_b64decode(good + "=" * (-len(good) % 4)))
    data["k"] = ["x", "y"]
    forged = base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")
    with pytest.raises(InvalidInput, match="not one this server returned"):
        service.list_items(p, budget=500, cursor=forged)


@pytest.mark.sqlite_only
def test_a_write_in_flight_when_a_sqlite_listing_began_is_still_served(p):
    """SQLite's twin of the test below: a write holding the file's lock when the listing
    begins stamps its rows before the listing's first page can see them. The listing
    starts once that write is done, so its rows are no older than the listing."""
    import threading

    from mayinsa.store import get_store

    for t in ideas(20, seed=84):
        _save(p, "idea", t.text)
    holding, written = threading.Event(), {}

    def writer():
        with get_store().write():  # the lock is held from here to the commit
            written["r"] = _save(p, "idea", "Ship the zebra-race digest every Friday.")
            holding.set()
            threading.Event().wait(0.5)

    w = threading.Thread(target=writer)
    w.start()
    try:
        assert holding.wait(10)
        first = service.list_items(p, kind="item", budget=500)
    finally:
        w.join()
    seen, cursor = [e.item for e in first.entries], first.next_cursor
    while cursor:
        page = service.list_items(p, kind="item", budget=500, cursor=cursor)
        seen += [e.item for e in page.entries]
        cursor = page.next_cursor
    assert written["r"].item in seen and len(seen) == len(set(seen)) == 21


@pytest.mark.sqlite_only
def test_a_listing_behind_a_write_that_never_ends_is_a_conflict_not_a_crash(p, monkeypatch):
    """A listing waits for the write in flight (milliseconds, normally). A write that
    holds the file past the busy timeout makes it a typed Conflict (HTTP 409, a tool
    error), never a raw driver error."""
    from mayinsa.config import get_settings
    from mayinsa.core.errors import Conflict
    from tests.sql import separate_transaction

    _save(p, "idea", ideas(1, seed=85)[0].text)
    monkeypatch.setenv("LOCK_TIMEOUT_MS", "300")
    get_settings.cache_clear()
    from mayinsa.store import sqlite

    sqlite.close_connections()  # reconnect with the short busy timeout
    try:
        with separate_transaction():
            with pytest.raises(Conflict, match="a write is holding the store"):
                service.list_items(p, kind="item")
        assert service.list_items(p, kind="item").total == 1  # the write ended: it lists
    finally:
        monkeypatch.delenv("LOCK_TIMEOUT_MS")
        get_settings.cache_clear()
        sqlite.close_connections()


@pytest.mark.postgres_only  # Postgres' oldest open transaction; SQLite's twin is above
def test_a_write_in_flight_when_the_listing_began_is_still_served(p):
    """A write's rows carry its transaction's start time. One that began before the
    listing but commits after its first page would look older than the listing and
    land behind the cursor; the listing starts from the oldest open transaction."""
    import os

    import psycopg

    from mayinsa.config import get_settings

    for t in ideas(20, seed=84):
        _save(p, "idea", t.text)
    ids = fetch_one("SELECT p.id::text AS pid, t.id::text AS tid FROM fg_projects p JOIN fg_types t "
                    "ON t.project_id = p.id WHERE p.slug = %s AND t.slug = 'idea'", (p,))
    with psycopg.connect(get_settings().database_url) as writer:
        writer.execute("SELECT 1")  # the writer's transaction is open from here
        first = service.list_items(p, kind="item", budget=500)
        row = writer.execute(
            "INSERT INTO fg_memories (project_id, type_id, content, dedup_hash) "
            "VALUES (%s, %s, 'Ship the zebra-race digest every Friday.', %s) RETURNING item_no",
            (ids["pid"], ids["tid"], os.urandom(32))).fetchone()
        writer.commit()
    seen, cursor = [e.item for e in first.entries], first.next_cursor
    while cursor:
        page = service.list_items(p, kind="item", budget=500, cursor=cursor)
        seen += [e.item for e in page.entries]
        cursor = page.next_cursor
    assert f"#{row[0]}" in seen and len(seen) == len(set(seen)) == 21
