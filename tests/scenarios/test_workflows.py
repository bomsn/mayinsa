"""Real agent workflows as exact, deterministic checks. Each scenario builds a known
history, drives it through the adapter (what an agent can do) and checks the outcome
against ground truth (what must be true). Known gaps are listed in baseline.json."""

from __future__ import annotations

import multiprocessing as mp

import pytest

from . import oracle
from .adapter import Memory, call, call_json
from .generators import ideas, long_form_body, notes, scored_backlog

cap = pytest.mark.capability


# --------------------------------------------------------------------------- list
@cap("list")
def test_list_all_open_items_exactly(mem: Memory):
    """A month of ideas, some finished or dropped: "what's still open?" must return every
    open item and nothing else, however many there are."""
    pool = ideas(60, seed=7)
    saved = [mem.save("idea", i.text).item for i in pool]
    done, dropped = saved[5:17], saved[30:36]
    for item in done:
        mem.update(item, status="done")
    for item in dropped:
        mem.update(item, status="dropped")
    expected_open = set(saved) - set(done) - set(dropped)

    items, pages = mem.list_all(type="idea", status="open")
    assert {i.item for i in items} == expected_open
    assert len(items) == len(expected_open) == 42  # no duplicates either
    assert pages[0].total == 42


@cap("list")
def test_list_520_items_complete_within_token_budget(mem: Memory):
    """Listing everything must never be silently capped and never blow the agent's
    context: every page fits the budget, and the pages together are complete."""
    texts = notes(520, seed=3)
    saved = {mem.save("note", t).item for t in texts}
    assert len(saved) == 520

    items, pages = mem.list_all(type="note", token_budget=2000)
    assert all(p.tokens <= 2000 for p in pages)
    assert len(items) == 520 and {i.item for i in items} == saved
    assert pages[0].total == 520


# --------------------------------------------------------------------------- rank
@cap("rank")
def test_rank_by_roi_with_unscored_block(mem: Memory):
    """"Which has the highest ROI?" needs every scored item in exact ROI order, and the
    unscored ones counted separately, never silently dropped."""
    backlog = scored_backlog(n_scored=20, n_unscored=5, seed=11)
    item_of = {mem.save("idea", s.idea.text, fields=s.fields).item: s for s in backlog}

    result = mem.rank(type="idea", by="roi")
    expected = sorted((i for i, s in item_of.items() if s.roi is not None),
                      key=lambda i: item_of[i].roi, reverse=True)
    assert [r.item for r in result.ranked] == expected
    assert {u.item for u in result.unscored} == {i for i, s in item_of.items() if s.roi is None}


# --------------------------------------------------------------------------- identity
@cap("identity")
def test_item_id_stable_across_edits(mem: Memory):
    """The id an agent was given keeps working after edits ("mark #42 done" a week later)."""
    first = mem.save("idea", ideas(1, seed=5)[0].text).item
    mem.update(first, summary="Run the Reddit series weekly, starting with pricing data.")
    mem.update(first, summary="Run the Reddit series biweekly, starting with churn data.")
    assert mem.get(first).summary == "Run the Reddit series biweekly, starting with churn data."
    assert oracle.live_count(mem.project, "idea") == 1


# --------------------------------------------------------------------------- updates
@cap("updates")
def test_supersede_chain_resolves_to_head(mem: Memory):
    """An idea revised three times (multi-hop) leaves exactly one live version, and any
    old id resolves to it."""
    v1, v2, v3, v4 = (i.text for i in ideas(4, seed=21))
    a = mem.save("idea", v1).item
    b = mem.save("idea", v2, supersedes=a).item
    c = mem.save("idea", v3, supersedes=b).item
    d = mem.save("idea", v4, supersedes=c).item
    live = {r["content"] for r in oracle.live_rows(mem.project, "idea")}
    assert live == {v4}
    assert mem.get(a).summary == v4
    assert d is not None


@cap("updates")
def test_canonical_rule_revisions_never_resurface(mem: Memory):
    """A rule changed three times: only the current wording is pinned, and the retired
    wordings never come back as live answers."""
    wordings = ["Tone is formal and cautious.", "Tone is neutral and plain.",
                "Tone is confident, plain, and evidence-first.",
                "Tone is warm, direct, and evidence-first."]
    for text in wordings:
        mem.save("rule", text, subject="tone")
    pinned = [p.text for p in mem.context().pinned if p.type == "rule"]
    assert pinned == [wordings[-1]]
    hits = {h.summary for h in mem.search("formal and cautious tone")}
    assert not hits & set(wordings[:-1])


@cap("updates")
def test_correction_in_other_niche_leaves_one_live_version(mem: Memory):
    """A correction written while working in a sub-area replaces the project-wide fact
    instead of leaving two live, contradictory versions."""
    mem.create_niche("gtm/reddit")
    mem.save("rule", "Pricing starts at $49 per month.", subject="pricing")
    mem.save("rule", "Pricing starts at $59 per month.", subject="pricing", niche="gtm/reddit")
    live = [r for r in oracle.live_rows(mem.project, "rule") if r["subject"] == "pricing"]
    assert [r["content"] for r in live] == ["Pricing starts at $59 per month."]


# --------------------------------------------------------------------------- dedup
@cap("dedup")
def test_reworded_resave_returns_similar_candidate(mem: Memory):
    """The same idea restated weeks later in new words: the write must point the agent
    at the existing item so it can merge, instead of silently starting a parallel copy."""
    idea = ideas(1, seed=9)[0]
    original = mem.save("idea", idea.text).item
    again = mem.save("idea", idea.reworded)
    assert (again.status == "deduped" and again.item == original) or original in again.similar


@cap("dedup")
def test_recalled_text_resaved_is_deduped(mem: Memory):
    """An agent that re-saves text it was just shown must not create a copy (the
    recall -> re-extract feedback loop behind runaway duplicate memories)."""
    text = notes(1, seed=4)[0]
    mem.save("note", text)
    shown = next(h.summary for h in mem.search(text.split()[2]))
    again = mem.save("note", shown)
    assert again.status == "deduped"
    assert oracle.live_count(mem.project, "note") == 1


# --------------------------------------------------------------------------- longform
@cap("longform")
def test_long_form_body_survives_intact(mem: Memory):
    """An hour of discussion saved as a plan keeps its rationale verbatim: options,
    decision, evidence (with a commit SHA), open questions."""
    body = long_form_body()
    r = mem.save("idea", "Plan: weekly Reddit data series, recycled as LinkedIn carousels.",
                 body=body)
    assert r.status == "stored", r.reason
    assert mem.get(r.item).body == body


# --------------------------------------------------------------------------- rules
@cap("rules")
def test_pinned_rules_present_at_session_start(mem: Memory):
    rules = {f"r{i}": f"House rule {i}: {t}" for i, t in enumerate(notes(5, seed=8))}
    for subject, text in rules.items():
        mem.save("rule", text, subject=subject)
    pinned = {p.text for p in mem.context().pinned}
    assert set(rules.values()) <= pinned


@cap("rules")
def test_pinned_rules_capped_with_overflow_hint(mem: Memory):
    """60 always-on rules would drown the agent (instruction-count research): the pack
    must cap them and say how many were held back, so none is silently lost."""
    for i, text in enumerate(notes(60, seed=12, words=6)):
        mem.save("rule", f"Rule {i}: {text}", subject=f"r{i}")
    pack = mem.context()
    shown = len([p for p in pack.pinned if p.type == "rule"])
    assert shown < 60
    assert any(str(60 - shown) in h for h in pack.catalog.hints)


@cap("rules")
def test_agent_inferred_rule_is_proposed_not_pinned(mem: Memory):
    """A rule the agent inferred on its own must not become always-on (self-generated
    guidance hurts); it waits as 'proposed' until the user confirms it."""
    mem.save("rule", "Always open posts with a statistic.", subject="hooks", origin="agent")
    pack = mem.context()
    assert all("statistic" not in p.text for p in pack.pinned)
    assert any("proposed" in h for h in pack.catalog.hints)


# --------------------------------------------------------------------------- placement
@cap("placement")
def test_typo_niche_is_refused_with_suggestion(mem: Memory):
    mem.create_niche("gtm/reddit")
    with pytest.raises(Exception, match="gtm/reddit"):
        mem.save("note", "Karma gates first-comment links.", niche="gtm/redit")
    assert oracle.live_count(mem.project) == 0


# --------------------------------------------------------------------------- staleness
@cap("staleness")
def test_untouched_open_items_flagged_stale(mem: Memory):
    """Open items nobody touched for over a month are flagged on listing, so status rot
    is visible without anyone reviewing the backlog."""
    pool = ideas(10, seed=31)
    for idea in pool:
        mem.save("idea", idea.text)
    old = [i.text for i in pool[:5]]
    oracle.backdate(mem.project, 45, contents=old)
    items, _ = mem.list_all(type="idea", status="open")
    assert {i.summary for i in items if i.stale} == set(old)


# --------------------------------------------------------------------------- concurrency
@cap("concurrency")
def test_two_processes_writing_concurrently(mem: Memory):
    """Two agent clients (separate processes) writing at once: no errors, no lost
    writes, and their identical saves collapse to one."""
    texts = notes(45, seed=40)
    shared = texts[40:]
    ctx = mp.get_context("spawn")
    out = ctx.Queue()
    from ._worker import write_batch

    procs = [ctx.Process(target=write_batch, args=(mem.project, batch, shared, out))
             for batch in (texts[:20], texts[20:40])]
    for p in procs:
        p.start()
    errors = [e for _ in procs for e in out.get(timeout=120)]
    for p in procs:
        p.join(timeout=30)
    assert errors == []
    assert oracle.live_count(mem.project, "note") == 45


# --------------------------------------------------------------------------- compatibility
@cap("compat")
def test_old_clients_keep_working(mem: Memory):
    """Skills and sessions written against the old tools (log a post, check claims,
    recall, edit and forget by memory id) keep working, unchanged, while they migrate."""
    claim = "Zebrafin answers cite brand forums twice as often as review sites."
    logged = call_json("log_entry", project=mem.project, date="2026-10-05", platform="reddit",
                       identity="u/brand", claim=claim)
    assert logged["status"] == "stored" and "deprecated" in logged
    claims = call_json("find_claims", project=mem.project, topic="zebrafin brand forums")
    assert [c["id"] for c in claims["claims"]] == [logged["id"]]
    recalled = call_json("recall", project=mem.project, query="zebrafin")
    assert [r["id"] for r in recalled["results"]] == [logged["id"]]
    edited = call("update", memory_id=logged["id"],
                  content="2026-10-05 reddit claim=Zebrafin answers cite forums 3x as often.")
    assert edited.startswith("updated ")
    assert [r["content"] for r in oracle.live_rows(mem.project, "content-ledger")] == [
        "2026-10-05 reddit claim=Zebrafin answers cite forums 3x as often."]
    call("forget", memory_id=logged["id"])  # the old id still reaches the item
    assert oracle.live_count(mem.project, "content-ledger") == 0


# --------------------------------------------------------------------------- identity
@cap("identity")
def test_an_old_version_id_reaches_the_item_as_it_is_now(mem: Memory):
    """An id handed out months ago (a pack, a log line) names the item, not the frozen
    wording it had then."""
    first = mem.save("idea", ideas(1, seed=61)[0].text)
    mem.update(first.item, summary="Run the churn series monthly, starting in November.")
    mem.update(first.item, summary="Run the churn series monthly, starting in December.")
    now = mem.get(first.version_id)
    assert now.item.endswith(first.item) and now.summary.endswith("starting in December.")


# --------------------------------------------------------------------------- batch
@cap("batch")
def test_a_batch_saves_every_good_entry(mem: Memory):
    """An agent saving a session's worth of ideas at once: a typo in one entry costs that
    entry only, and says why."""
    mem.create_niche("gtm/reddit")
    texts = [i.text for i in ideas(4, seed=62)]
    results = mem.save_many([
        {"type": "idea", "content": texts[0]},
        {"type": "idea", "content": texts[1], "niche": "gtm/redit"},
        {"type": "idea", "content": texts[2], "niche": "gtm/reddit"},
        {"type": "idea"},
        {"type": "idea", "content": texts[3], "fields": {"impact": 4}},
    ])
    assert [r.status for r in results] == ["stored", "rejected", "stored", "rejected", "stored"]
    assert "gtm/reddit" in results[1].reason
    assert {r["content"] for r in oracle.live_rows(mem.project, "idea")} == {
        texts[0], texts[2], texts[3]}


# --------------------------------------------------------------------------- rules
@cap("rules")
def test_the_user_confirming_a_proposal_puts_it_in_force(mem: Memory):
    """The agent's own inference waits; the moment the user says it, it is a rule."""
    text = "Reddit posts go out on Tuesday mornings."
    proposed = mem.save("rule", text, subject="post day", origin="agent")
    assert "proposal" in (proposed.note or "")
    assert text not in {p.text for p in mem.context().pinned}
    confirmed = mem.save("rule", text, subject="post day")
    assert confirmed.item == proposed.item and "in force" in (confirmed.note or "")
    assert text in {p.text for p in mem.context().pinned}
    assert oracle.live_status(mem.project, text) == "active"


@cap("rationale")
def test_a_decisions_reason_survives_a_reset(mem: Memory):
    """Why a decision was made is what a new session loses first. Saved with its reason,
    the next session's pack marks the rule +why and get() returns the reason word for
    word; a rule saved without one is advised to add it and carries no marker."""
    reason = ("Monthly prices first lost 30% of annual signups in the March test; annual "
              "first kept conversion flat. Reopen if monthly churn drops under 3%.")
    kept = mem.save("rule", "Pricing pages show the annual price first.", subject="price order",
                    body=reason)
    bare = mem.save("rule", "Support replies within one business day.", subject="support sla")
    assert "no reason saved" not in (kept.note or "") and "no reason saved" in (bare.note or "")

    # a new session: nothing but what memory pushes
    pinned = {r.item: r for r in mem.context().pinned}
    assert pinned[kept.item].why and not pinned[bare.item].why
    assert pinned[kept.item].origin == pinned[bare.item].origin == "user"
    assert mem.get(kept.item).body == reason
    assert oracle.row(kept.version_id)["body"] == reason


# --------------------------------------------------------------------------- merge
@cap("updates")
def test_a_merged_item_leads_to_what_it_was_merged_into(mem: Memory):
    """Two wordings of one idea, merged: either reference now reads the survivor, and the
    list holds one item."""
    idea = ideas(1, seed=63)[0]
    keep = mem.save("idea", idea.text).item
    copy = mem.save("idea", idea.reworded).item
    merged = mem.update(copy, merged_into=keep)
    assert merged.item == keep
    assert mem.get(copy).item == keep and mem.get(copy).summary == idea.text
    items, _ = mem.list_all(type="idea")
    assert [i.item for i in items] == [keep]
    assert oracle.live_count(mem.project, "idea") == 1


# --------------------------------------------------------------------------- withdrawal
@cap("withdrawal")
def test_forgetting_withdraws_text_merged_into_the_item(mem: Memory):
    """A detail saved by mistake, merged into another item, then the item withdrawn:
    no read may serve that text again, not even history."""
    secret = "Pricing pilot client is Zebrafin Corp at 40 percent discount."
    keep = mem.save("note", "Pricing pilot ran with one design partner in September.").item
    leak = mem.save("note", secret).item
    mem.update(leak, merged_into=keep)
    mem.forget(keep)
    for query in ("zebrafin", "pricing pilot discount"):
        assert not mem.search(query, include_superseded=True)
    claims = call_json("find_claims", project=mem.project, topic="zebrafin pricing pilot")
    assert claims["claims"] == []


# --------------------------------------------------------------------------- list
@cap("list")
def test_a_listing_stays_complete_while_others_write(mem: Memory):
    """Paging through the backlog while another session adds and edits items: when the
    agent reaches the end it has seen every item that exists, none twice by accident."""
    saved = [mem.save("idea", i.text).item for i in ideas(40, seed=64)]
    first = mem.list(type="idea", token_budget=500)
    assert first.next_cursor
    seen = [i.item for i in first.items]
    unseen = [s for s in saved if s not in seen]
    other = Memory(mem.project)  # a second agent session on the same project
    added = other.save("idea", "Ship a public AI-citation index for agencies every quarter.").item
    other.update(seen[0], summary="Run the pricing teardown as a live workshop instead.")
    other.update(unseen[-1], summary="Publish the referral benchmark with every engine split.")
    cursor = first.next_cursor
    while cursor:
        page = mem.list(type="idea", token_budget=500, cursor=cursor)
        seen += [i.item for i in page.items]
        cursor = page.next_cursor
    assert set(seen) == oracle.live_items(mem.project, "idea") and added in seen
    assert len(seen) == len(set(seen)) + 1  # only the item edited after it was served repeats
