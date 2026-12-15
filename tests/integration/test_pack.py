"""The context pack under real pressure: rules in force are capped and ordered by who set
them and how much they matter, every held-back rule is named, and records and matches
always make it in. Modeled on the live-production failure (41 rules in scope, the pack
showed 18 and dropped every global preference and every record).
"""

from __future__ import annotations

import re
import threading
import time

import psycopg
import pytest

from mayinsa.config import get_settings
from mayinsa.core import pack as pack_module
from mayinsa.core import service
from tests.sql import fetch_all, fetch_one, tx
from tests.scenarios import oracle
from tests.scenarios.generators import ideas, notes


def _setup(project: str) -> str:
    service.create_type(project, "brand-voice", kind="rule", priority=95,
                        subject_keys=["aspect"])
    service.create_type(project, "hard-decisions", kind="rule", priority=80,
                        subject_keys=["topic"])
    service.create_type(project, "content-ledger", kind="record", digest_n=5)
    service.create_type(project, "research", kind="note")
    service.create_type(project, "idea", kind="item")
    service.create_niche(project, "gtm/reddit")
    return project


def _rule(project, type_, key, text, niche=None, **kw):
    field = "aspect" if type_ == "brand-voice" else "topic"
    r = service.remember(project=project, niche=niche, type=type_, content=text,
                         metadata={field: key}, **kw)
    assert r.status.value == "stored", r.reason
    return r


def _held_back(pack) -> tuple[int, list[str]]:
    hint = next(h for h in pack.catalog.hints if "more rule(s) in force" in h)
    count = int(hint.split(" ", 1)[0])
    named = re.findall(r"(?:global)?#\d+", hint.split(":", 1)[1].split(". They apply")[0])
    return count, named


def _ref_no(r) -> int:
    return fetch_one("SELECT item_no FROM fg_memories WHERE id = %s", (r.id,))["item_no"]


def _in_force(project: str) -> set[str]:
    rows = fetch_all("SELECT m.item_no FROM fg_memories m JOIN fg_projects p ON p.id = m.project_id "
                     "JOIN fg_types t ON t.id = m.type_id WHERE p.slug = %s AND t.kind = 'rule' "
                     "AND m.status = 'active' AND m.expired_at IS NULL", (project,))
    return {f"#{r['item_no']}" for r in rows}


def test_rules_never_starve_records_and_every_held_back_rule_is_named(project):
    p = _setup(project)
    long_rule = ("Every figure in a post must match the source data, be dated, and be re-checked "
                 "after any rewrite of the body; numbers that cannot be traced are cut. ")
    for i in range(41):
        _rule(p, "hard-decisions", f"decision-{i}", f"Decision {i}: {long_rule * 2}",
              niche="gtm/reddit" if i % 5 == 0 else None)
    for t in notes(3, seed=70):
        service.remember(project=p, niche="gtm/reddit", type="content-ledger", content=t)
    service.remember(project=p, niche=None, type="research",
                     content="Karma gates first-comment links on most large subreddits.")

    pack = service.context(p, niche="gtm/reddit", hint="karma first comment links")
    shown = [i.item for i in pack.pinned]
    count, named = _held_back(pack)
    assert 0 < len(shown) < 41 and count == len(named) == 41 - len(shown)
    assert set(shown) | set(named) == _in_force(p) and not set(shown) & set(named)
    assert sum(len(i.text) for i in pack.pinned) <= get_settings().pinned_max_chars
    assert pack.digests and pack.digests[0].n == 3  # records still in the pack
    assert any("Karma gates" in m.text for m in pack.matches)
    assert pack.meta.truncated is True
    assert not any("trimmed to fit the budget" in h for h in pack.catalog.hints)


def test_scope_outranks_priority_and_global_rules_have_their_own_cap(project, global_items):
    p = _setup(project)
    imported = [_rule(p, "hard-decisions", f"d{i}", f"Decision {i}: {notes(1, seed=71 + i)[0]}")
                for i in range(30)]
    with tx() as cur:
        cur.execute("UPDATE fg_memories SET origin = 'import' WHERE id = ANY(%s::uuid[])",
                    ([r.id for r in imported],))
    pref = service.remember(project="global", niche=None, type="preference",
                            metadata={"aspect": "pack-order-test"},
                            content="Prefer plain words; no hype in any deliverable.")
    old_pref = service.remember(project="global", niche=None, type="preference",
                                metadata={"aspect": "pack-order-imported"},
                                content="Prefer ISO dates in every written record.")
    global_items += [fetch_one("SELECT item_no FROM fg_memories WHERE id = %s", (r.id,))["item_no"]
                     for r in (pref, old_pref)]
    with tx() as cur:
        cur.execute("UPDATE fg_memories SET origin = 'import' WHERE id = %s", (old_pref.id,))
    reddit = _rule(p, "hard-decisions", "reddit", "No links in the first Reddit comment.",
                   niche="gtm/reddit")
    voice = _rule(p, "brand-voice", "tone", "Tone is warm, direct and evidence-first.")

    pack = service.context(p, niche="gtm/reddit")
    order = [i.id for i in pack.pinned]
    # the project's rules fill the project cap: the user's (this niche, then project-wide),
    # then imported ones newest first; 32 rules, so the 2 oldest imported are held back
    assert order[:2] == [reddit.id, voice.id]
    assert order[2:30] == [r.id for r in reversed(imported)][:28]
    # global rules follow under their own cap, user-set before imported: 30 project rules
    # never crowd them out (they used to compete for one cap and lose)
    assert order[30:] == [pref.id, old_pref.id]
    count, named = _held_back(pack)
    assert count == 2 and named == [f"#{_ref_no(r)}" for r in imported[:2]][::-1]


def test_rules_the_user_set_come_before_imported_ones(project):
    p = _setup(project)
    # written oldest first, so recency alone would give the reverse order
    niche = _rule(p, "hard-decisions", "reddit-links", "No links in the first Reddit comment.",
                  niche="gtm/reddit")
    said = _rule(p, "hard-decisions", "trial", "Trials last 14 days, no card required.")
    imported = _rule(p, "hard-decisions", "pricing", "Pricing starts at $49 per month.")
    with tx() as cur:
        cur.execute("UPDATE fg_memories SET origin = 'import' WHERE id = %s", (imported.id,))
    order = [i.id for i in service.context(p, niche="gtm/reddit").pinned]
    # same priority: the user's own rules first, the more specific one ahead
    assert order == [niche.id, said.id, imported.id]


def test_proposed_rules_are_named_until_the_user_confirms(project):
    p = _setup(project)
    proposal = _rule(p, "hard-decisions", "hooks", "Always open posts with a statistic.",
                     origin="agent")
    pack = service.context(p)
    hint = next(h for h in pack.catalog.hints if "proposed rule(s)" in h)
    assert hint.startswith("1 proposed rule(s)") and proposal.item in hint
    assert all(i.id != proposal.id for i in pack.pinned)

    confirmed = service.remember(project=p, niche=None, type="hard-decisions",
                                 content="Always open posts with a statistic.",
                                 metadata={"topic": "hooks"}, origin="user")
    pack = service.context(p)
    assert not any("proposed rule(s)" in h for h in pack.catalog.hints)
    assert confirmed.id in {i.id for i in pack.pinned}


def test_backlog_line_counts_open_and_stale_items(project):
    p = _setup(project)
    pool = ideas(5, seed=72)
    refs_ = [service.remember(project=p, niche=None, type="idea", content=i.text).item
             for i in pool]
    service.update(refs_[0], project=p, status="done")
    service.update(refs_[1], project=p, status="parked")
    oracle.backdate(p, 40, contents=[pool[1].text, pool[2].text, pool[3].text])
    hint = next(h for h in service.context(p).catalog.hints if h.startswith("Backlog:"))
    # open = open/active/parked; stale = open/active untouched 30+ days (parked waits)
    assert hint.startswith("Backlog: 4 open item(s), 2 stale;")


@pytest.mark.postgres_only  # a row lock held elsewhere; SQLite's twin holds its write lock
def test_shown_items_are_stamped_and_a_locked_row_never_blocks_the_pack(project):
    p = _setup(project)
    rules = [_rule(p, "hard-decisions", f"s{i}", f"Stamped rule {i}: {notes(1, seed=73 + i)[0]}")
             for i in range(3)]
    db_url = get_settings().database_url
    locked = threading.Event()
    release = threading.Event()

    def hold_lock():
        with psycopg.connect(db_url) as conn, conn.transaction():
            conn.execute("SELECT 1 FROM fg_memories WHERE id = %s FOR UPDATE", (rules[0].id,))
            locked.set()
            release.wait(30)

    holder = threading.Thread(target=hold_lock)
    holder.start()
    try:
        assert locked.wait(10)
        started = time.monotonic()
        pack = service.context(p)
        assert time.monotonic() - started < 3  # skipped the locked row, never waited
        assert {i.id for i in pack.pinned} == {r.id for r in rules}
    finally:
        release.set()
        holder.join()
    stamped = {r["id"]: r["last_surfaced_at"] for r in fetch_all(
        "SELECT id::text AS id, last_surfaced_at FROM fg_memories WHERE id = ANY(%s::uuid[])",
        ([r.id for r in rules],))}
    assert stamped[rules[0].id] is None
    assert stamped[rules[1].id] is not None and stamped[rules[2].id] is not None

    # stamped at most hourly: a second pack right away leaves the stamps alone
    service.context(p)
    again = {r["id"]: r["last_surfaced_at"] for r in fetch_all(
        "SELECT id::text AS id, last_surfaced_at FROM fg_memories WHERE id = ANY(%s::uuid[])",
        ([r.id for r in rules[1:]],))}
    assert again == {k: v for k, v in stamped.items() if k != rules[0].id}


def test_rules_shown_never_depend_on_the_budget(project):
    """Live servers keep CONTEXT_TOKEN_BUDGET=1500 from an old .env: the rules shown
    must not shrink with it (a share of the budget did: 10 rules instead of 20)."""
    p = _setup(project)
    for i in range(30):
        _rule(p, "hard-decisions", f"b{i}", f"Decision {i}: {'a considered, dated rule. ' * 8}")
    shown = {b: [i.id for i in service.context(p, budget_tokens=b).pinned]
             for b in (0, 200, 1500, 100_000)}
    assert len({tuple(v) for v in shown.values()}) == 1 and len(shown[1500]) > 15


def test_the_hint_names_every_held_back_rule_and_the_cap_that_held_it(project):
    p = _setup(project)
    for i in range(75):
        _rule(p, "hard-decisions", f"c{i}", f"Short rule {i}.")
    count, named = _held_back(service.context(p))
    hint = next(h for h in service.context(p).catalog.hints if "more rule(s) in force" in h)
    assert count == len(named) == 45 and set(named) <= _in_force(p)
    meta = service.context(p).meta
    assert (meta.held_back, meta.pinned_max_rules, meta.pinned_max_chars) == (45, 30, 6000)
    assert "30 rules (PINNED_MAX_RULES)" in hint and "PINNED_MAX_CHARS" not in hint
    # each is labelled with its type and the start of its text, to judge whether it applies
    assert re.search(re.escape(named[0]) + r' hard-decisions "Short rule \d+\."', hint)

    q = f"{p}-chars"
    service.create_project(q)
    try:
        _setup(q)
        for i in range(10):
            _rule(q, "hard-decisions", f"l{i}", f"Long rule {i}: {'x ' * 900}")
        hint = next(h for h in service.context(q).catalog.hints if "more rule(s) in force" in h)
        assert "6,000 characters (PINNED_MAX_CHARS)" in hint and "PINNED_MAX_RULES" not in hint
    finally:
        with tx() as cur:
            cur.execute("DELETE FROM fg_projects WHERE slug = %s", (q,))


def test_global_rules_have_their_own_cap_named_when_it_bites(project, global_items,
                                                             monkeypatch):
    p = _setup(project)
    for i in range(30):
        _rule(p, "hard-decisions", f"g{i}", f"Project rule {i}.")
    prefs = [service.remember(project="global", niche=None, type="preference",
                              metadata={"aspect": f"held-global-test-{i}"}, content=text)
             for i, text in enumerate(("Prefer short paragraphs in every deliverable.",
                                       "Prefer ISO dates in every written record."))]
    global_items += [_ref_no(r) for r in prefs]
    pack = service.context(p)
    assert {r.id for r in prefs} <= {i.id for i in pack.pinned}  # a full project cap: still in
    assert pack.meta.held_back == 0
    assert any("this project's rule wins" in h for h in pack.catalog.hints)
    assert (pack.meta.pinned_global_max_rules, pack.meta.pinned_global_max_chars) == (15, 4000)

    monkeypatch.setenv("PINNED_GLOBAL_MAX_RULES", "1")
    get_settings.cache_clear()
    try:
        pack = service.context(p)
        count, named = _held_back(pack)
        hint = next(h for h in pack.catalog.hints if "more rule(s) in force" in h)
        assert count == 1 and named == [f"global#{global_items[0]}"]  # equal rules: newest first
        assert "the global cap of 1 rules (PINNED_GLOBAL_MAX_RULES)" in hint
        assert "PINNED_MAX" not in hint  # the project's caps didn't bite
        assert len([i for i in pack.pinned if i.item.startswith("#")]) == 30
    finally:
        monkeypatch.delenv("PINNED_GLOBAL_MAX_RULES")
        get_settings.cache_clear()


def test_proposed_rules_follow_the_type_filter(project):
    p = _setup(project)
    proposal = _rule(p, "hard-decisions", "hooks", "Always open posts with a statistic.",
                     origin="agent")
    assert any(proposal.item in h for h in service.context(p).catalog.hints)
    filtered = service.context(p, type="brand-voice").catalog.hints
    assert not any("proposed rule(s)" in h for h in filtered)


@pytest.mark.postgres_only  # Postgres' key-share lock; SQLite has no row locks
def test_a_row_under_a_key_share_lock_is_still_stamped(project):
    """A new version's supersedes_id check takes FOR KEY SHARE on the old row. The stamp
    takes NO KEY UPDATE, which coexists with it: neither waits, and the row is stamped."""
    p = _setup(project)
    rule = _rule(p, "hard-decisions", "ks", "Key-share rule stays stampable.")
    db_url = get_settings().database_url
    locked, release = threading.Event(), threading.Event()

    def hold_key_share():
        with psycopg.connect(db_url) as conn, conn.transaction():
            conn.execute("SELECT 1 FROM fg_memories WHERE id = %s FOR KEY SHARE", (rule.id,))
            locked.set()
            release.wait(30)

    holder = threading.Thread(target=hold_key_share)
    holder.start()
    try:
        assert locked.wait(10)
        service.context(p)
    finally:
        release.set()
        holder.join()
    row = fetch_one("SELECT last_surfaced_at FROM fg_memories WHERE id = %s", (rule.id,))
    assert row["last_surfaced_at"] is not None


@pytest.mark.postgres_only  # a read-only Postgres session; SQLite's twin is query_only
def test_a_read_only_database_still_serves_packs_and_says_so_once(project, caplog):
    from mayinsa import db
    from mayinsa.core import surfacing

    p = _setup(project)
    _rule(p, "hard-decisions", "ro", "Read-only rule still shows.")
    surfacing._stamp_failed_logged = False
    conn = db._get_conn()
    conn.execute("SET default_transaction_read_only = on")
    try:
        with caplog.at_level("WARNING", logger="mayinsa"):
            for _ in range(2):
                assert [i.text for i in service.context(p).pinned] == ["Read-only rule still shows."]
    finally:
        conn.execute("SET default_transaction_read_only = off")
        surfacing._stamp_failed_logged = False
    warnings = [r for r in caplog.records if "last_surfaced_at" in r.getMessage()]
    assert len(warnings) == 1


def _sqlite_conn():
    import sqlite3

    from mayinsa.store import sqlite_path

    return sqlite3.connect(sqlite_path(get_settings().database_url), isolation_level=None)


@pytest.mark.sqlite_only
def test_a_writer_holding_the_file_never_blocks_the_pack_and_stamps_wait(project):
    """SQLite has one write lock for the whole file: while another process holds it, the
    pack is served at once (never waits out the busy timeout) and stamps nothing; the
    next pack stamps what it showed, at most daily."""
    p = _setup(project)
    rules = [_rule(p, "hard-decisions", f"w{i}", f"Writer-held rule {i}: {notes(1, seed=81 + i)[0]}")
             for i in range(3)]
    holder = _sqlite_conn()
    holder.execute("BEGIN IMMEDIATE")
    try:
        started = time.monotonic()
        pack = service.context(p)
        assert time.monotonic() - started < 3  # the busy timeout is 10s: it never waited
        assert {i.id for i in pack.pinned} == {r.id for r in rules}
    finally:
        holder.execute("ROLLBACK")
        holder.close()

    def stamps(ids):
        return {r["id"]: r["last_surfaced_at"] for r in fetch_all(
            "SELECT id::text AS id, last_surfaced_at FROM fg_memories WHERE id = ANY(%s)",
            (ids,))}

    ids = [r.id for r in rules]
    assert set(stamps(ids).values()) == {None}
    service.context(p)
    stamped = stamps(ids)
    assert None not in stamped.values()
    service.context(p)  # stamped at most daily: a second pack leaves the stamps alone
    assert stamps(ids) == stamped


@pytest.mark.sqlite_only
def test_a_read_only_file_still_serves_packs_and_says_so_once(project, caplog):
    from mayinsa.core import surfacing
    from mayinsa.store.sqlite import _connection

    p = _setup(project)
    _rule(p, "hard-decisions", "ro", "Read-only rule still shows.")
    surfacing._stamp_failed_logged = False
    settings = get_settings()
    from mayinsa.store import sqlite_path

    conn = _connection(sqlite_path(settings.database_url), settings)
    conn.execute("PRAGMA query_only = ON")
    try:
        with caplog.at_level("WARNING", logger="mayinsa"):
            for _ in range(2):
                assert [i.text for i in service.context(p).pinned] == ["Read-only rule still shows."]
    finally:
        conn.execute("PRAGMA query_only = OFF")
        surfacing._stamp_failed_logged = False
    warnings = [r for r in caplog.records if "last_surfaced_at" in r.getMessage()]
    assert len(warnings) == 1


def test_a_large_rulebook_never_turns_the_hint_into_a_second_rulebook(project):
    """Labels say what a held-back rule is about while they fit a fixed allowance; past
    it the rest are named by number, so every rule is still named and the hint stays small."""
    p = _setup(project)
    for i in range(200):
        _rule(p, "hard-decisions", f"big{i}", f"Rule number {i} about a distinct pricing detail.")
    pack = service.context(p, budget_tokens=0)
    count, named = _held_back(pack)
    hint = next(h for h in pack.catalog.hints if "more rule(s) in force" in h)
    assert count == len(set(named)) == 170 and set(named) <= _in_force(p)
    assert "; and by number: " in hint
    assert len(hint) < pack_module.HELD_LABEL_CHARS + 170 * 7 + 400


def test_every_section_beside_the_rules_is_charged_to_the_budget(project):
    from mayinsa.core import render
    from mayinsa.core.ranking import estimate_tokens

    p = _setup(project)
    service.create_type(p, "pointer", kind="pointer", subject_keys=["name"])
    for i, t in enumerate(notes(12, seed=97)):
        service.remember(project=p, niche=None, type="research", content=f"Zebrafin: {t}")
        service.remember(project=p, niche=None, type="content-ledger", content=t)
        service.remember(project=p, niche=None, type="pointer", content=f"Runbook {i}: {t}",
                         metadata={"name": f"rb{i}"})
    shown_matches = 0
    for budget in range(60, 1100, 7):  # every boundary between sections, matches included
        pack = service.context(p, hint="zebrafin", budget_tokens=budget)
        shown_matches += len(pack.matches)
        text = render.context(pack)
        spent = 0
        for section in text.split("\n\n"):
            head, *lines = section.split("\n")
            if head.startswith(("Recent ", "Matches for ", "See also:")):
                spent += estimate_tokens(head) + 2 + sum(estimate_tokens(x) + 1 for x in lines)
        assert spent <= budget, (budget, spent)
        assert pack.meta.used_tokens <= budget
    assert shown_matches > 0  # the sweep reached the matches section


def test_a_pack_narrowed_to_one_type_says_global_rules_are_left_out(project):
    p = _setup(project)
    _rule(p, "brand-voice", "tone", "Tone is warm.")
    hints = service.context(p, type="brand-voice").catalog.hints
    assert any("narrowed to type 'brand-voice'" in h and "global rules" in h for h in hints)
    assert not any("apply here too" in h for h in hints)
