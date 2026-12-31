"""The context pack under real pressure: rules in force are capped and ordered by who set
them and how much they matter, every other one is named by title, and records and matches
always make it in.
"""

from __future__ import annotations

import threading
import time

import psycopg
import pytest

from mayinsa.config import get_settings
from mayinsa.core import render, service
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


def _named(pack) -> set[str]:
    """Every rule the pack names, in full or by title, as an agent reads the text."""
    text, shown = render.context(pack), {i.item for i in pack.pinned}
    lines = text.splitlines()
    titled = {t.item for t in pack.titles}
    assert all(f"{t.item}: {t.title}" in lines for t in pack.titles)
    assert all(any(ln.startswith(f"{item} ") for ln in lines) for item in shown)
    assert not shown & titled and pack.meta.held_back == len(titled) + pack.meta.unnamed + (
        pack.meta.unnamed_global)
    return shown | titled


def _ref_no(r) -> int:
    return fetch_one("SELECT item_no FROM fg_memories WHERE id = %s", (r.id,))["item_no"]


def _in_force(project: str) -> set[str]:
    rows = fetch_all("SELECT m.item_no FROM fg_memories m JOIN fg_projects p ON p.id = m.project_id "
                     "JOIN fg_types t ON t.id = m.type_id WHERE p.slug = %s AND t.kind = 'rule' "
                     "AND m.status = 'active' AND m.expired_at IS NULL", (project,))
    return {f"#{r['item_no']}" for r in rows}


def test_rules_never_starve_records_and_every_rule_in_force_is_named(project):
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
    assert 0 < len(pack.pinned) < 41 and len(pack.pinned) + len(pack.titles) == 41
    assert _named(pack) == _in_force(p)
    assert sum(len(i.text) for i in pack.pinned) <= get_settings().pinned_max_chars
    assert pack.digests and pack.digests[0].n == 3  # records still in the pack
    assert any("Karma gates" in m.text for m in pack.matches)
    assert pack.meta.truncated is False  # nothing is missing: the rest are there by title
    assert not any("trimmed to fit the budget" in h for h in pack.catalog.hints)
    # and the agent is told, in the call it would make, to open the ones that matter
    assert (f"Also in force, by title ({len(pack.titles)}). Before you start, read the ones that "
            f'touch your task: get(items=["{pack.titles[0].item}"], project="{p}"):'
            ) in render.context(pack)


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
    # then imported ones newest first; 32 rules, so the 2 oldest imported come by title
    assert order[:2] == [reddit.id, voice.id]
    assert order[2:30] == [r.id for r in reversed(imported)][:28]
    # global rules follow under their own cap, user-set before imported: 30 project rules
    # never crowd them out
    assert order[30:] == [pref.id, old_pref.id]
    assert [t.item for t in pack.titles] == [f"#{_ref_no(r)}" for r in imported[:2]][::-1]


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
    hint = next(h for h in pack.catalog.hints if "suggested rule(s)" in h)
    assert hint.startswith("1 suggested rule(s)") and proposal.item in hint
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
    """The rules have room of their own: a small CONTEXT_TOKEN_BUDGET leaves out records and
    matches, never a rule."""
    p = _setup(project)
    for i in range(30):
        _rule(p, "hard-decisions", f"b{i}", f"Decision {i}: {'a considered, dated rule. ' * 8}")
    shown = {b: [i.id for i in service.context(p, budget_tokens=b).pinned]
             for b in (0, 200, 1500, 100_000)}
    assert len({tuple(v) for v in shown.values()}) == 1 and len(shown[1500]) > 15


def test_a_rule_past_either_cap_arrives_by_the_title_its_writer_gave(project):
    p = _setup(project)
    for i in range(45):
        service.remember(project=p, niche=None, type="hard-decisions", subject=f"c{i}",
                         content=f"Short rule {i}.", title=f"Name of rule {i}")
    pack = service.context(p)
    assert (pack.meta.held_back, pack.meta.pinned_max_rules, pack.meta.pinned_max_chars) == (
        15, 30, 6000)
    assert _named(pack) == _in_force(p)
    assert {t.title for t in pack.titles} == {f"Name of rule {i}" for i in range(15)}

    q = f"{p}-chars"
    service.create_project(q)
    try:
        _setup(q)
        for i in range(10):
            _rule(q, "hard-decisions", f"l{i}", f"Long rule {i}: {'x ' * 900}")
        pack = service.context(q)
        assert 0 < len(pack.pinned) < 10 and _named(pack) == _in_force(q)
        # nobody wrote a title: the first words stand in, and nothing was made up or stored
        assert all(t.title.startswith("Long rule ") and len(t.title) <= 80 for t in pack.titles)
        assert fetch_one("SELECT count(*) AS n FROM fg_memories m JOIN fg_projects p "
                         "ON p.id = m.project_id WHERE p.slug = %s AND m.title IS NOT NULL",
                         (q,))["n"] == 0
    finally:
        with tx() as cur:
            cur.execute("DELETE FROM fg_projects WHERE slug = %s", (q,))


def test_global_rules_have_their_own_cap_and_come_by_title_past_it(project, global_items,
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
        # equal rules: newest first
        assert [t.item for t in pack.titles] == [f"global#{global_items[0]}"]
        assert _named(pack) >= {f"global#{n}" for n in global_items}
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
    from mayinsa.core import faults

    p = _setup(project)
    _rule(p, "hard-decisions", "ro", "Read-only rule still shows.")
    faults._said.clear()
    conn = db._get_conn()
    conn.execute("SET default_transaction_read_only = on")
    try:
        with caplog.at_level("WARNING", logger="mayinsa"):
            for _ in range(2):
                assert [i.text for i in service.context(p).pinned] == ["Read-only rule still shows."]
    finally:
        conn.execute("SET default_transaction_read_only = off")
        faults._said.clear()
    warnings = [r for r in caplog.records if faults.Fault.SHOWN in r.getMessage()]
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
    from mayinsa.core import faults
    from mayinsa.store.sqlite import _connection

    p = _setup(project)
    _rule(p, "hard-decisions", "ro", "Read-only rule still shows.")
    faults._said.clear()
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
        faults._said.clear()
    warnings = [r for r in caplog.records if faults.Fault.SHOWN in r.getMessage()]
    assert len(warnings) == 1


def test_past_the_room_for_titles_the_rest_are_counted_and_listed_by_one_call(project):
    p = _setup(project)
    for i in range(260):
        _rule(p, "hard-decisions", f"big{i}",
              f"Rule number {i} about one more distinct pricing detail nobody may overlook today.")
    pack = service.context(p, budget_tokens=0)
    rest = pack.meta.unnamed
    assert rest > 0 and len(pack.titles) >= 150
    assert len(_named(pack)) == 260 - rest
    assert sum(len(render.title_line(t)) + 1 for t in pack.titles) <= (
        get_settings().pinned_titles_max_chars)
    assert (f"{rest} more of this project's rules apply and are not named here: "
            f'list(project="{p}", kind="rule") shows them. There are too many rules here: tell '
            "the user.") in render.context(pack)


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
