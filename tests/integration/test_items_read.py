"""list / rank / search / get: complete, counted, budgeted reads over items.

Expected answers come from what the test wrote or from stored rows (SQL), never from
the read under test. Page sizes are measured on the JSON an MCP client actually reads.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from psycopg.types.json import Json

from mayinsa.core import render, service
from mayinsa.core.errors import InvalidInput, NotFound
from mayinsa.core.ranking import estimate_tokens
from tests.sql import fetch_all, fetch_one, tx
from tests.integration.provenance import saved_on
from tests.scenarios import oracle
from tests.scenarios.generators import ideas, long_form_body, notes, scored_backlog


@pytest.fixture()
def p(project):
    service.create_type(project, "idea", kind="item")
    service.create_type(project, "rule", kind="rule", subject_keys=["topic"])
    service.create_type(project, "log", kind="record")
    service.create_type(project, "note", kind="note")
    for path in ("gtm/reddit", "gtm/linkedin", "blog"):
        service.create_niche(project, path)
    return project


def _save(project, type_, text, **kw):
    r = service.remember(project=project, niche=kw.pop("niche", None), type=type_,
                         content=text, **kw)
    assert r.status.value in ("stored", "updated"), r.reason
    return r


def _read_tokens(result) -> int:
    """The page as an MCP client reads it: the list tool's compact text."""
    return estimate_tokens(render.page(result))


def _walk(fn, **kw):
    pages = [fn(**kw)]
    while pages[-1].next_cursor:
        pages.append(fn(**kw, cursor=pages[-1].next_cursor))
    return [e for pg in pages for e in pg.entries], pages


def _items_by_status(project: str) -> dict[str, set[str]]:
    rows = fetch_all("SELECT m.item_no, m.status FROM fg_memories m JOIN fg_projects p "
                     "ON p.id = m.project_id WHERE p.slug = %s AND m.expired_at IS NULL",
                     (project,))
    out: dict[str, set[str]] = {}
    for r in rows:
        out.setdefault(r["status"] or "-", set()).add(f"#{r['item_no']}")
    return out


# --------------------------------------------------------------------------- list


def test_default_list_leaves_out_finished_work_and_counts_it(p):
    saved = [_save(p, "idea", i.text).item for i in ideas(6, seed=41)]
    service.update(saved[0], project=p, status="done")
    service.update(saved[1], project=p, status="done")
    service.update(saved[2], project=p, status="dropped")
    service.update(saved[3], project=p, status="parked")
    service.update(saved[4], project=p, status="active")
    note_refs = {_save(p, "note", t).item for t in notes(2, seed=42)}
    rule = _save(p, "rule", "Tone is plain and direct.", metadata={"topic": "tone"}).item
    service.update(rule, project=p, status="retired")
    truth = _items_by_status(p)

    page = service.list_items(p)
    assert {e.item for e in page.entries} == truth["parked"] | truth["active"] | truth["open"] | note_refs
    assert page.total == len(page.entries) == 5
    assert page.hidden == {"done": 2, "dropped": 1, "retired": 1}
    assert "2 done" in page.note and "status='all'" in page.note

    everything = service.list_items(p, status="all")
    assert everything.total == 9 and everything.hidden is None and everything.note is None
    assert {e.item for e in service.list_items(p, status="done").entries} == truth["done"]
    both = service.list_items(p, status="open, active")
    assert {e.item for e in both.entries} == truth["open"] | truth["active"]  # no notes
    with pytest.raises(InvalidInput, match="unknown status 'finished'.*parked"):
        service.list_items(p, status="finished")


def test_niche_filter_covers_the_subtree_only(p):
    texts = notes(5, seed=43)
    where = [None, "gtm/reddit", "gtm/linkedin", "blog", None]
    refs = [_save(p, "note", t, niche=n).item for t, n in zip(texts, where, strict=True)]
    _save(p, "note", notes(1, seed=44)[0], niche="gtm", create_missing=True)
    gtm_row = fetch_one("SELECT item_no FROM fg_memories m JOIN fg_niches n ON n.id = m.niche_id "
                        "JOIN fg_projects p ON p.id = m.project_id WHERE p.slug = %s "
                        "AND n.slug = 'gtm'", (p,))

    got = {e.item for e in service.list_items(p, niche="gtm").entries}
    assert got == {refs[1], refs[2], f"#{gtm_row['item_no']}"}
    assert {e.item for e in service.list_items(p, niche="gtm/reddit").entries} == {refs[1]}
    with pytest.raises(NotFound, match="gtm/reddit"):
        service.list_items(p, niche="gtm/redit")


def test_every_page_fits_the_budget_and_pages_cover_everything_once(p):
    texts = notes(110, seed=45)
    # long summaries too: a single line must still fit the smallest page
    texts += [" ".join(notes(16, seed=46 + i, words=14)) for i in range(4)]
    saved = {_save(p, "note", t).item for t in texts}
    assert max(len(t) for t in texts) > 1500

    for budget, floor in ((500, 500), (10, 500), (2500, 2500)):
        entries, pages = _walk(service.list_items, project=p, budget=budget)
        assert [e.item for e in entries].count(entries[0].item) == 1
        assert len(entries) == len(saved) and {e.item for e in entries} == saved
        assert all(pg.total == len(saved) for pg in pages)
        assert all(1 <= pg.returned == len(pg.items) for pg in pages)
        assert all(_read_tokens(pg) <= floor for pg in pages), [_read_tokens(pg) for pg in pages]
    assert len(pages) > 1
    # lines carry the gist; the whole summary stays one get() away
    long_line = next(line for pg in pages for line in pg.items if "…" in line)
    summary = long_line.split(": ", 1)[1].rsplit(" [user ", 1)[0]  # the provenance tag ends it
    assert len(summary) <= 200 and summary.endswith("…")
    assert not summary[-2].isspace()  # cut on a word boundary, then marked


def test_paging_survives_edits_between_pages(p):
    pool = ideas(30, seed=47)
    saved = [_save(p, "idea", i.text).item for i in pool]
    first = service.list_items(p, status="all", budget=500)
    assert first.next_cursor
    unseen = [s for s in saved if s not in {e.item for e in first.entries}]
    # edit and finish items not yet listed: new versions, same item numbers
    service.update(unseen[0], project=p, content=pool[saved.index(unseen[0])].reworded)
    service.update(unseen[1], project=p, status="done")

    entries = list(first.entries)
    cursor = first.next_cursor
    while cursor:
        page = service.list_items(p, status="all", budget=500, cursor=cursor)
        entries += page.entries
        cursor = page.next_cursor
    assert sorted(e.item for e in entries) == sorted(saved)  # each exactly once


def test_cursor_is_bound_to_its_listing(p):
    for t in notes(40, seed=48):
        _save(p, "note", t)
    cursor = service.list_items(p, type="note", budget=500).next_cursor
    assert cursor
    with pytest.raises(InvalidInput, match="different filters"):
        service.list_items(p, type="note", sort="oldest", budget=500, cursor=cursor)
    with pytest.raises(InvalidInput, match="not one this server returned"):
        service.list_items(p, type="note", cursor="not-a-cursor!")
    with pytest.raises(InvalidInput, match="unknown sort"):
        service.list_items(p, sort="random")


def test_sorts_and_groups(p):
    texts = notes(6, seed=49)
    refs = [_save(p, "note", t, niche="blog" if i % 2 else None).item
            for i, t in enumerate(texts)]
    numbers = [int(r[1:]) for r in refs]
    oracle.backdate(p, 10, contents=[texts[4]])  # #5 touched long ago
    oracle.backdate(p, 3, contents=[texts[0]])

    newest = [e.item_no for e in service.list_items(p, sort="newest").entries]
    assert newest == sorted(numbers, reverse=True)
    assert [e.item_no for e in service.list_items(p, sort="oldest").entries] == sorted(numbers)
    touched = [e.item_no for e in service.list_items(p, sort="touched").entries]
    assert touched[-2:] == [numbers[0], numbers[4]]  # 3 days, then 10 days ago

    grouped = service.list_items(p, group_by="niche")
    assert grouped.groups == {"blog": 3, "(no niche)": 3}
    assert [e.niche for e in grouped.entries] == [None] * 3 + ["blog"] * 3
    with pytest.raises(InvalidInput, match="unknown group_by"):
        service.list_items(p, group_by="colour")


def test_stale_flags_only_open_work_untouched_for_a_month(p):
    pool = ideas(6, seed=50)
    refs = [_save(p, "idea", i.text).item for i in pool]
    service.update(refs[1], project=p, status="active")
    service.update(refs[2], project=p, status="parked")
    service.update(refs[3], project=p, status="done")
    oracle.backdate(p, 40, contents=[i.text for i in pool[:5]])
    # re-saving an item confirms it: no new version, but it was touched today
    again = service.remember(project=p, niche=None, type="idea", content=pool[4].text)
    assert again.status.value == "deduped"

    stale = {e.item for e in service.list_items(p, status="all").entries if e.stale}
    assert stale == {refs[0], refs[1]}  # open and active; parked waits on purpose
    line = next(x for x in service.list_items(p).items if x.startswith(refs[0] + " "))
    assert "40d stale" in line
    service.update(refs[0], project=p, status="active")  # any change is a touch
    assert {e.item for e in service.list_items(p).entries if e.stale} == {refs[1]}


def test_possible_duplicates_are_marked_never_hidden(p):
    idea = ideas(1, seed=9)[0]
    a = _save(p, "idea", idea.text)
    b = _save(p, "idea", idea.reworded)
    assert [s.item for s in b.similar] == [a.item]

    page = service.list_items(p)
    by_item = {e.item: e for e in page.entries}
    assert set(by_item) == {a.item, b.item}
    assert by_item[a.item].similar == [b.item] and by_item[b.item].similar == [a.item]
    assert f"[similar: {a.item}] [user {saved_on(b.id)}]" in [
        line[line.index("[similar"):] for line in page.items if "[similar" in line]

    service.update(b.item, project=p, merged_into=a.item)
    after = service.list_items(p)
    assert [e.item for e in after.entries] == [a.item] and after.entries[0].similar == []


# --------------------------------------------------------------------------- rank


def test_rank_orders_exactly_and_keeps_unscored(p):
    backlog = scored_backlog(n_scored=12, n_unscored=3, seed=51)
    ref_of = {_save(p, "idea", s.idea.text, fields=s.fields or None).item: s for s in backlog}
    extra = ideas(20, seed=52)[-3:]
    partial = _save(p, "idea", extra[0].text, fields={"impact": 5}).item  # not fully scored
    tie_a = _save(p, "idea", extra[1].text, fields={"impact": 2, "effort": 1, "confidence": 1}).item
    tie_b = _save(p, "idea", extra[2].text, fields={"impact": 1, "effort": 1, "confidence": 2}).item
    finished = next(r for r, s in ref_of.items() if s.roi is not None)
    service.update(finished, project=p, status="done")

    roi = {r: s.roi for r, s in ref_of.items() if r != finished}
    roi.update({tie_a: 2.0, tie_b: 2.0, partial: None})
    scored = sorted((r for r, v in roi.items() if v is not None),
                    key=lambda r: (-roi[r], int(r[1:])))
    unscored = sorted((r for r, v in roi.items() if v is None), key=lambda r: int(r[1:]))

    entries, pages = _walk(service.rank, project=p, budget=500)
    assert [e.item for e in entries] == scored + unscored
    assert pages[0].scored == len(scored) and pages[0].unscored == len(unscored) == 4
    assert pages[0].hidden == {"done": 1}
    top = pages[0].items[0]
    assert f"roi {round(roi[scored[0]], 2):g}" in top

    by_impact = [e.item for e in _walk(service.rank, project=p, by="impact")[0]]
    with_impact = [r for r in roi if r != partial and roi[r] is not None] + [partial]
    impact = {r: (ref_of[r].impact if r in ref_of else {tie_a: 2, tie_b: 1, partial: 5}[r])
              for r in with_impact}
    assert by_impact[:len(impact)] == sorted(impact, key=lambda r: (-impact[r], int(r[1:])))
    with pytest.raises(InvalidInput, match="unknown sort 'reach'; one of: newest, oldest, "
                                           "touched, roi, or a typed field: confidence"):
        service.rank(p, by="reach")
    with pytest.raises(InvalidInput, match="unknown sort 'reach'"):
        service.list_items(p, sort="reach")
    with pytest.raises(InvalidInput, match="group_by can't be combined with a sort by score"):
        service.list_items(p, sort="roi", group_by="type")


def test_rank_counts_scores_that_went_stale(p):
    a = _save(p, "idea", ideas(2, seed=53)[0].text,
              fields={"impact": 3, "effort": 2, "confidence": 4}).item
    _save(p, "idea", ideas(2, seed=53)[1].text, fields={"impact": 1, "effort": 1, "confidence": 1})
    head = fetch_one("SELECT m.id::text AS id, m.fields FROM fg_memories m "
                     "JOIN fg_projects x ON x.id = m.project_id WHERE x.slug = %s "
                     "AND m.item_no = %s AND m.expired_at IS NULL", (p, int(a[1:])))
    scored = (datetime.now(UTC) - timedelta(days=45)).isoformat(timespec="seconds")
    with tx() as cur:
        cur.execute("UPDATE fg_memories SET fields = %s WHERE id = %s",
                    (Json({**head["fields"], "scored_at": scored}), head["id"]))
    assert service.rank(p).stale_scores == 1


# --------------------------------------------------------------------------- search


def test_search_reads_bodies_and_flags_old_versions(p):
    body = long_form_body() + "\nRisk register mentions the quokkaprotocol fallback."
    planned = _save(p, "idea", "Plan: weekly Reddit data series.", body=body, niche="gtm/reddit")
    hits = service.search(p, "quokkaprotocol")
    assert [e.item for e in hits.entries] == [planned.item]
    assert "+body" in hits.items[0]

    old = _save(p, "note", "The zanzibar pricing test ran in March.", niche="blog")
    service.update(old.item, project=p, content="The pricing test ran in March and April.")
    assert service.search(p, "zanzibar").entries == []
    found = service.search(p, "zanzibar", include_superseded=True)
    assert [(e.item, e.live) for e in found.entries] == [(old.item, False)]
    assert " old-version " in found.items[0]
    # the compactor archives old versions; they are still history
    with tx() as cur:
        cur.execute("UPDATE fg_memories SET tier = 'archive' WHERE id = %s", (old.id,))
    assert [e.item for e in service.search(p, "zanzibar", include_superseded=True).entries] == [old.item]

    # niche scope is context's: the niche, its parents and project-wide, not siblings
    assert service.search(p, "pricing test", niche="gtm/reddit").entries == []
    assert service.search(p, "pricing test", niche="blog").entries[0].item == old.item
    service.update(planned.item, project=p, status="done")
    assert service.search(p, "quokkaprotocol", status="open").entries == []
    assert service.search(p, "quokkaprotocol", status="done").entries[0].item == planned.item
    with pytest.raises(InvalidInput, match="needs a query"):
        service.search(p, "  ")


@pytest.mark.parametrize("query", [
    '"okapiquest', 'okapiquest"', 'okapiquest -sprint', 'summary: okapiquest', 'body : okapiquest',
    'okapiquest AND OR NOT', 'NEAR(okapiquest sprint)', 'okapiquest*', '^okapiquest',
    '(okapiquest', 'okapiquest)', "o'kapiquest okapiquest", '{summary body}: okapiquest',
    'okapiquest + sprint', 'okapiquest|sprint', 'okapiquest & !sprint', 'okapiquest <-> x',
    'okapiquest\\', '%okapiquest_', '"okapiquest sprint"', 'okapiquest"',
])
def test_search_reads_any_text_as_words(p, query):
    """The query is the user's words, never query syntax: quotes, operators, column
    filters and wildcards can't break a search or change what it matches."""
    hit = _save(p, "note", "Plan the okapiquest sprint review with the whole design team "
                           "on Thursday afternoon, after the metrics call.")
    _save(p, "note", "An unrelated entry about pricing pages.")
    found = service.search(p, query)
    assert [e.item for e in found.entries] == [hit.item], query


def test_a_query_of_only_common_words_ranks_the_closest_line_first(p):
    """No term is left to rank by, so similarity alone orders the matches (Postgres
    scored them all NULL and fell back to date order: the exact line came last)."""
    exact = _save(p, "note", "We did it all.")
    _save(p, "note", "We did it all again.")
    _save(p, "note", "We did it all, then rested.")
    found = service.search(p, "we did it all").entries
    assert len(found) == 3 and found[0].item == exact.item


def test_accents_are_part_of_a_word_on_both_stores(p):
    hit = _save(p, "note", "The naïve café pricing guide for agencies.")
    assert [e.item for e in service.search(p, "café").entries] == [hit.item]
    assert [e.item for e in service.search(p, "naïve").entries] == [hit.item]
    # an unaccented spelling is another word (similarity alone is too low to match)
    assert service.search(p, "cafe").entries == []


def test_quoted_words_are_a_phrase(p):
    """Quotes ask for the words together, in that order (they always did); only a
    leading '-' stopped being an operator."""
    hit = _save(p, "note", "Plan the okapiquest sprint review with the whole design team "
                           "on Thursday afternoon, after the metrics call.")
    assert [e.item for e in service.search(p, "sprint okapiquest").entries] == [hit.item]
    assert [e.item for e in service.search(p, '"okapiquest sprint"').entries] == [hit.item]
    assert service.search(p, '"sprint okapiquest"').entries == []


@pytest.mark.parametrize("query", ["platform_source_shifts defects found",
                                   "2026-07-08 x identity=founderhandle"])
def test_a_joined_name_in_the_query_finds_its_own_row_first(p, query):
    """A name joined by punctuation is one phrase, not its parts: read as separate words,
    'x', '2026' or 'platform' matched every row that merely mentions them, and a row
    repeating them outranked the one entry that names the thing (found on production
    data)."""
    exact, decoy = {
        "platform_source_shifts defects found": (
            "platform_source_shifts defects found 2026-09-23, to hand to a dev agent: peer "
            "comparison ignores direct citations and the weekly table repeats rows.",
            "Platform review: source counts shift per platform, source by source, platform by "
            "platform; the shifts repeat in every source and on every platform."),
        "2026-07-08 x identity=founderhandle": (
            "2026-07-08 x identity=founderhandle lever=free-tool topic=launch of the free "
            "open-source audit skill, with a mockup image of the chat UI.",
            "Measured 2026-07-01, 2026-07-15, 2026-08-02 and 2026-08-08: x posts by the identity "
            "team, x threads in 2026, identity checks in 2026."),
    }[query]
    own = _save(p, "note", exact)
    _save(p, "note", decoy)
    assert [e.item for e in service.search(p, query).entries][0] == own.item


def test_a_query_of_only_common_words_matches_by_similarity_alone(p):
    """Stop words carry no meaning to match on; a query made only of them still finds a
    line that is close to it as a whole, and nothing that merely contains 'the'."""
    close = _save(p, "note", "We did it all and then some.")
    _save(p, "note", "Pricing tiers: all of them were then cut.")  # shares 'all', 'then'
    assert [e.item for e in service.search(p, "we did it all and then some").entries] == [close.item]


def test_a_summary_match_ranks_above_the_same_words_in_a_body(p):
    in_body = _save(p, "note", "Weekly review notes.", body="The capybara launch slipped a week.")
    in_summary = _save(p, "note", "The capybara launch slipped a week.")
    assert [e.item for e in service.search(p, "capybara launch").entries] == [
        in_summary.item, in_body.item]


def test_a_term_in_the_body_adds_to_the_score_at_half_weight(p):
    """The store's scores, which order every search: a body match counts (a line that
    shares no trigram with the query still scores), and less than the same term in the
    summary."""
    from mayinsa.store import get_store

    in_body = _save(p, "note", "Weekly review notes.", body="Mentions the quokkaprotocol fallback.")
    in_summary = _save(p, "note", "The quokkaprotocol fallback is documented.")
    with get_store().read() as tx:
        project_id = tx.project(p)["id"]
        scores = {s.memory_id: s.score for s in tx.text_search(
            project_id, None, tx.type_ids(project_id), "quokkaprotocol", 10)}
    assert scores[in_body.id] > 0
    assert scores[in_summary.id] > scores[in_body.id]


# --------------------------------------------------------------------------- get


def test_a_version_id_in_capitals_names_the_same_item(p):
    """A UUID is case-insensitive (Postgres' uuid type compares it so); a client that
    upper-cases ids must reach the same item on every store."""
    r = _save(p, "note", "The capitalised-id note about tapir pricing.")
    shouted = r.id.upper()
    assert service.get_items([shouted], project=p).items[0].item == r.item
    edited = service.update(shouted, project=p, content="The capitalised-id note, edited.")
    assert edited.item == r.item and edited.status.value == "updated"
    assert service.forget(edited.id.upper(), project=p)["item"] == r.item


def test_get_returns_the_whole_item_and_its_story(p):
    from mayinsa.identity import Caller, acting_as

    idea = ideas(2, seed=54)
    body = long_form_body()
    with acting_as(Caller(actor="user:7", client="claude-code")):
        first = _save(p, "idea", idea[0].text, body=body, niche="gtm/reddit",
                      fields={"impact": 4, "effort": 2, "confidence": 3},
                      metadata={"source_url": "https://example.com/thread"})
    service.update(first.item, project=p, status="active")
    service.update(first.item, project=p, content=idea[0].text.replace("series", "run"))
    dup = _save(p, "idea", idea[0].reworded)
    other = _save(p, "idea", idea[1].text)
    service.update(other.item, project=p, merged_into=first.item)

    r = service.get_items([first.item, first.id, other.item, "#999"], project=p, history=True)
    d, by_old_id, via_merge = r.items
    assert d.item == first.item and d.body == body and d.niche == "gtm/reddit"
    assert d.fields["impact"] == 4 and d.roi == 6.0 and d.status == "active"
    assert d.metadata == {"source_url": "https://example.com/thread"}
    assert d.created_by == "user:7" and d.origin == "user"
    # history is the item's own versions plus what was merged into it (a merge keeps the
    # merged text in the target's history), oldest first
    assert [v.merged_from for v in d.history] == [None, None, None, other.item]
    own = [v for v in d.history if v.merged_from is None]
    assert d.versions == 3 and [v.live for v in own] == [False, False, True]
    # each version names the client that wrote it: the later edits came through none
    assert [v.client for v in own] == ["claude-code", None, None] and d.client is None
    assert d.history[0].summary == idea[0].text and d.history[3].summary == idea[1].text
    assert d.links == {"possible_dup": [dup.item], "merged_from": [other.item]}
    assert by_old_id.item == first.item and by_old_id.followed_to == first.item
    assert via_merge.item == first.item and via_merge.followed_to == first.item
    assert r.errors == [{"ref": "#999", "error": "no item #999 in this project"}]

    service.forget(dup.item, project=p)
    assert service.get_items([first.item], project=p).items[0].links == {
        "merged_from": [other.item]}  # a forgotten candidate is noise
    with pytest.raises(InvalidInput, match="at most 25"):
        service.get_items([first.item] * 26, project=p)


def test_reference_errors_say_what_happened(p):
    gone = _save(p, "note", notes(1, seed=55)[0]).item
    service.forget(gone, project=p)
    with pytest.raises(NotFound, match=f"{gone} was forgotten"):
        service.update(gone, project=p, content="Back again.")
    with pytest.raises(NotFound, match="no item #999 in this project"):
        service.update("#999", project=p, content="Never existed.")


def test_a_number_no_store_could_hand_out_names_no_item(p):
    """Past 2^53 no project has an item (and SQLite can't even bind such a number): the
    answer is the same words as for any missing item, on every path that takes one."""
    huge = "#" + "9" * 25
    item = _save(p, "idea", ideas(1, seed=56)[0].text).item
    assert service.get_items([huge], project=p).errors[0]["error"] == (
        f"no item {huge} in this project")
    for call in (lambda: service.update(huge, project=p, status="done"),
                 lambda: service.forget(huge, project=p),
                 lambda: service.update(item, project=p, merged_into=huge),
                 lambda: service.get_items([f"{p}{huge}"])):
        try:
            result = call()
        except NotFound as e:
            assert "no item" in str(e)
        else:
            assert "no item" in result.errors[0]["error"]
    with pytest.raises(NotFound, match=f"no item {huge} in this project"):
        service.remember(project=p, niche=None, type="idea", content=ideas(2, seed=56)[1].text,
                         supersedes=huge)


def test_line_format(p):
    first = _save(p, "idea", "Ship the pricing teardown as a carousel.", niche="gtm/reddit",
                  body="x" * 120, fields={"impact": 4, "effort": 2, "confidence": 3})
    # labelled values, not bare columns: '@' marks the niche, i/e/c the scores; the line
    # ends with who declared it and when (no client: the core was called directly)
    day = saved_on(first.id)
    assert service.list_items(p).items == [
        f"{first.item} idea open @gtm/reddit i4 e2 c3 0d: "
        f"Ship the pricing teardown as a carousel. [+body 120 chars] [user {day}]"]
    assert service.rank(p).items == [
        f"{first.item} idea open @gtm/reddit i4 e2 c3 roi 6 0d: "
        f"Ship the pricing teardown as a carousel. [+body 120 chars] [user {day}]"]
    # a sort by score is the ranking itself: one tool answers both questions
    assert service.list_items(p, sort="roi").items == service.rank(p).items
    note = _save(p, "note", "Carousels outperform single images on the pricing post.")
    assert service.list_items(p, kind="note").items == [
        f"{note.item} note 0d: Carousels outperform single images on the pricing post. "
        f"[user {saved_on(note.id)}]"]


# --------------------------------------------------------------------------- review 2


def test_a_type_cannot_redeclare_a_built_in_score(p):
    from mayinsa.core.errors import MemError

    with pytest.raises(MemError, match="built-in score"):
        service.create_type(p, "task", kind="item",
                            content_schema={"typed_fields": {"effort": {"min": 0, "max": 5}}})


def test_search_status_filter_never_starves_the_results(p):
    texts = notes(61, seed=56)
    refs_ = [_save(p, "idea", f"{t} Runs on kafkaqueue.").item for t in texts]
    for r in refs_[:60]:
        service.update(r, project=p, status="done")
    hits = service.search(p, "kafkaqueue", status="open", limit=10)
    assert [e.item for e in hits.entries] == [refs_[60]] and hits.more is False
    done = service.search(p, "kafkaqueue", status="done", limit=10)
    assert len(done.entries) == 10 and done.more is True


def test_a_listing_by_touch_time_never_skips_an_item_edited_mid_listing(p):
    saved = [_save(p, "idea", i.text).item for i in ideas(30, seed=57)]
    first = service.list_items(p, sort="touched", status="all", budget=500)
    seen = [e.item for e in first.entries]
    unseen = [s for s in saved if s not in seen]
    # touching it moves it to the front of a touch-time order, behind the cursor
    service.update(unseen[-1], project=p, status="active")
    cursor, marked = first.next_cursor, []
    while cursor:
        page = service.list_items(p, sort="touched", status="all", budget=500, cursor=cursor)
        seen += [e.item for e in page.entries]
        marked += [e.item for e in page.entries if e.changed]
        assert all(("changed since this listing began" in line) == e.changed
                   for line, e in zip(page.items, page.entries, strict=True))
        cursor = page.next_cursor
    assert set(seen) == set(saved) and marked == [unseen[-1]]


def test_ranking_never_skips_an_item_rescored_mid_listing(p):
    backlog = scored_backlog(n_scored=30, n_unscored=0, seed=58)
    saved = [_save(p, "idea", s.idea.text, fields=s.fields).item for s in backlog]
    first = service.rank(p, budget=500)
    seen = [e.item for e in first.entries]
    unseen = [s for s in saved if s not in seen]
    service.update(unseen[-1], project=p, fields={"impact": 5, "effort": 1, "confidence": 5})
    cursor = first.next_cursor
    while cursor:
        page = service.rank(p, budget=500, cursor=cursor)
        seen += [e.item for e in page.entries]
        cursor = page.next_cursor
    assert set(seen) == set(saved)


def test_history_search_never_brings_back_a_forgotten_item(p):
    service.create_type(p, "claims", kind="note")
    gone = _save(p, "note", "The staging password is hunter2-zebra.")
    service.forget(gone.item, project=p)
    claim = _save(p, "claims", "Staging password rotation happens weekly.")
    service.forget(claim.item, project=p)
    assert service.search(p, "staging password", include_superseded=True).entries == []
    assert service.find_claims(p, "staging password", include_superseded=True).claims == []

    # merged items are history of what they went into
    keep = _save(p, "note", "Deploys run from the release branch on Tuesdays.")
    old = _save(p, "note", "Deploys go out on the zygomorph schedule.")
    service.update(old.item, project=p, merged_into=keep.item)
    hits = service.search(p, "zygomorph", include_superseded=True).entries
    assert [(e.item, e.live) for e in hits] == [(old.item, False)]


def test_group_counts_fit_the_page_and_add_up(p):
    texts = notes(120, seed=59)
    for i, t in enumerate(texts):
        service.create_niche(p, f"area-{i:03d}")
        _save(p, "note", t, niche=f"area-{i:03d}")
    entries, pages = _walk(service.list_items, project=p, group_by="niche", budget=500)
    assert len(entries) == 120 and all(_read_tokens(pg) <= 500 for pg in pages)
    assert sum(pages[0].groups.values()) == 120
    assert any(k.endswith("more groups)") for k in pages[0].groups)
    assert all(pg.groups is None for pg in pages[1:])
    assert len(pages) < 40  # many items per page, not one


def test_items_of_archived_types_are_counted_not_lost(p):
    service.create_type(p, "old-ideas", kind="item")
    _save(p, "old-ideas", ideas(2, seed=60)[0].text)
    live = _save(p, "idea", ideas(2, seed=60)[1].text).item
    with tx() as cur:
        cur.execute("UPDATE fg_types SET archived_at = now() WHERE slug = 'old-ideas' "
                    "AND project_id = (SELECT id FROM fg_projects WHERE slug = %s)", (p,))
    page = service.list_items(p, status="all")
    assert [e.item for e in page.entries] == [live]
    assert "1 item(s) in archived types" in page.note
    assert len(service.list_items(p, type="old-ideas").entries) == 1
    assert "archived types" in service.rank(p).note
    # nothing more goes where no read looks: a write naming the type is refused, created
    # on the fly or not, and leaves no row
    before = fetch_one("SELECT count(*) AS n FROM fg_memories")["n"]
    for create_missing in (False, True):
        with pytest.raises(InvalidInput, match="'old-ideas' is archived"):
            service.remember(project=p, niche=None, type="old-ideas",
                             content=ideas(3, seed=60)[2].text, create_missing=create_missing)
    batch = service.remember_many(p, [{"type": "old-ideas", "content": "A third idea."},
                                      {"type": "idea", "content": ideas(4, seed=60)[3].text}])
    assert [r.status.value for r in batch] == ["rejected", "stored"]
    assert "archived" in batch[0].reason
    assert fetch_one("SELECT count(*) AS n FROM fg_memories")["n"] == before + 1


def test_a_duplicate_warning_outlives_a_merge(p):
    idea = ideas(2, seed=9)
    a = _save(p, "idea", idea[0].text)
    b = _save(p, "idea", idea[0].reworded)
    c = _save(p, "idea", idea[1].text)
    assert [s.item for s in b.similar] == [a.item]
    service.update(b.item, project=p, merged_into=c.item)
    similar = {e.item: e.similar for e in service.list_items(p).entries}
    assert similar == {a.item: [c.item], c.item: [a.item]}
    assert service.get_items([a.item], project=p).items[0].links == {"possible_dup": [c.item]}


def test_cursors_belong_to_their_project_and_all_stands_alone(p, project):
    for t in notes(40, seed=61):
        _save(p, "note", t)
    cursor = service.list_items(p, budget=500).next_cursor
    service.create_project(f"{p}-twin")
    service.create_type(f"{p}-twin", "idea", kind="item")
    service.create_type(f"{p}-twin", "rule", kind="rule", subject_keys=["topic"])
    service.create_type(f"{p}-twin", "log", kind="record")
    service.create_type(f"{p}-twin", "note", kind="note")
    try:
        with pytest.raises(InvalidInput, match="different filters"):
            service.list_items(f"{p}-twin", budget=500, cursor=cursor)
    finally:
        with tx() as cur:
            cur.execute("DELETE FROM fg_projects WHERE slug = %s", (f"{p}-twin",))
    with pytest.raises(InvalidInput, match="pass it alone"):
        service.list_items(p, status="all,open")


# --------------------------------------------------------------------------- get budget


def _get_tokens(result) -> int:
    return estimate_tokens(render.get(result))


def test_get_never_cuts_an_item_and_names_what_did_not_fit(p):
    body = long_form_body()
    asked = [_save(p, "idea", i.text, body=body).item for i in ideas(8, seed=71)] + ["#999"]

    r = service.get_items(asked, project=p)
    shown = [d.item for d in r.items]
    # the items shown, then those left out, are exactly what was asked, in order
    assert shown + r.not_shown == asked[:-1] and r.not_shown and len(shown) > 1
    assert all(d.body == body for d in r.items)  # never cut
    assert r.errors == [{"ref": "#999", "error": "no item #999 in this project"}]
    assert _get_tokens(r) <= 10000
    # and as many as fit: one more would have passed the budget
    more = r.model_copy(update={"items": r.items + service.get_items(
        [r.not_shown[0]], project=p).items, "not_shown": r.not_shown[1:]})
    assert _get_tokens(more) > 10000
    text = render.get(r)
    assert f'get(items=["{r.not_shown[0]}"' in text and "Not shown" in text
    assert "history=true" not in text
    # what was asked with history is offered with history
    with_history = render.get(service.get_items(asked[:-1], project=p, history=True))
    assert "Not shown" in with_history and '"], history=true) and the same project' in with_history

    # what was left out is read with another get
    rest = service.get_items(r.not_shown, project=p)
    assert [d.item for d in rest.items] + rest.not_shown == r.not_shown

    # the first item always comes whole, even past a tiny budget, so a get can't stall
    tiny = service.get_items(asked[:3], project=p, budget=1)
    assert [d.item for d in tiny.items] == asked[:1] and tiny.items[0].body == body
    assert tiny.not_shown == asked[1:3]
    big = service.get_items(asked[:8], project=p, budget=10**9)
    # the largest answer stays under what Claude Code keeps in context (50,000 characters)
    assert len(big.items) + len(big.not_shown) == 8 and big.not_shown
    assert _get_tokens(big) <= 12000 and len(render.get(big)) < 50000


def test_a_history_longer_than_the_budget_continues_by_cursor(p):
    body = long_form_body()
    texts = [i.text for i in ideas(5, seed=72)]
    target = _save(p, "idea", texts[0], body=body)
    for i, t in enumerate(texts[1:]):
        other = _save(p, "idea", t, body=f"{body}\n\nVariant {i}.")
        service.update(other.item, project=p, merged_into=target.item)
    whole = service.get_items([target.item], project=p, history=True, budget=10**9).items[0]
    assert len(whole.history) == 5 and not whole.history_omitted  # everything fits 12,000

    pages, cursor = [], None
    for _ in range(len(whole.history) + 1):  # each answer serves at least one version
        r = service.get_items([target.item], project=p, history=True, budget=5000,
                              cursor=cursor)
        d = r.items[0]
        assert _get_tokens(r) <= 5000 or len(d.history) == 1
        assert d.continued == (cursor is not None)
        pages.append(d)
        cursor = d.history_cursor
        if cursor is None:
            break
        assert d.history_omitted and f'cursor="{cursor}"' in render.get(r)
    else:
        pytest.fail("the history never ended: a continuation served nothing new")
    assert len(pages) > 2
    # newest first across answers, each oldest first within: together the whole history
    served = [v for d in reversed(pages) for v in d.history]
    assert [v.id for v in served] == [v.id for v in whole.history]
    assert {v.summary for v in served} == set(texts)
    # a continuation repeats the item's head, not its text
    assert "Summary:" not in render.get(service.get_items(
        [target.item], project=p, history=True, budget=5000, cursor=pages[1].history_cursor))
    assert pages[0].body == body and "Summary:" in render.get(
        service.get_items([target.item], project=p, history=True, budget=5000))


def test_a_history_cursor_belongs_to_its_item(p):
    body = long_form_body()
    a, b = (_save(p, "idea", t.text, body=body) for t in ideas(2, seed=73))
    for t in ideas(4, seed=74):
        other = _save(p, "idea", t.text, body=body + t.text)
        service.update(other.item, project=p, merged_into=a.item)
    cursor = service.get_items([a.item], project=p, history=True, budget=2000).items[0].history_cursor
    assert cursor
    # the same item by its version id continues; another item refuses
    assert service.get_items([a.id], history=True, budget=2000, cursor=cursor).items[0].continued
    with pytest.raises(InvalidInput, match="different filters"):
        service.get_items([b.item], project=p, history=True, cursor=cursor)
    with pytest.raises(InvalidInput, match="alone, with history=true"):
        service.get_items([a.item, b.item], project=p, history=True, cursor=cursor)
    with pytest.raises(InvalidInput, match="alone, with history=true"):
        service.get_items([a.item], project=p, cursor=cursor)
    with pytest.raises(InvalidInput, match="not one this server returned"):
        service.get_items([a.item], project=p, history=True, cursor="garbage")
    # an item merged in between answers changes older parts of the history: the cursor
    # is refused in words (the history is read again), never served with a gap
    late = _save(p, "idea", ideas(5, seed=76)[4].text, body=body)
    service.update(late.item, project=p, merged_into=a.item)
    with pytest.raises(InvalidInput, match="history changed since the cursor was made"):
        service.get_items([a.item], project=p, history=True, budget=2000, cursor=cursor)


def test_a_merged_items_cleared_body_reads_as_cleared(p):
    """History shows a merged item's body where it changed. A body that was cleared is a
    change too; shown as nothing, it read as if the old body still held."""
    a, b = (t.text for t in ideas(2, seed=75))
    target = _save(p, "idea", a)
    other = _save(p, "idea", b, body="Two agencies asked for this on calls.")
    service.update(other.item, project=p, body="")
    service.update(other.item, project=p, merged_into=target.item)
    d = service.get_items([target.item], project=p, history=True).items[0]
    merged = [v for v in d.history if v.merged_from == other.item]
    assert [v.body for v in merged] == ["Two agencies asked for this on calls.", ""]
    text = render.get(service.get_items([target.item], project=p, history=True))
    assert text.index("Two agencies asked") < text.index("    Body: cleared")
    # an unchanged body (None) says nothing at all
    plain = _save(p, "idea", ideas(3, seed=75)[2].text)
    service.update(plain.item, project=p, merged_into=target.item)
    assert render.get(service.get_items([target.item], project=p, history=True)).count(
        "Body: cleared") == 1
