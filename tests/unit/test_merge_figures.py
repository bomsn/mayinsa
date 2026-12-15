"""Near-duplicates never swallow a changed figure, and a partial structured key
identifies nothing (deterministic dedup rules, no database)."""

from __future__ import annotations

from mayinsa.core import dedup, merge


def test_a_changed_figure_is_a_different_fact():
    a = "38% of AI citations in the November sample came from 3 domains."
    b = "41% of AI citations in the November sample came from 3 domains."
    reworded = "In the November sample, 38% of AI citations came from 3 domains."
    assert merge.same_figures(a, reworded) and not merge.same_figures(a, b)
    cands = [{"id": "v1", "item_no": 7, "content": a}]
    assert merge.best_near_dup(cands, b, 0.82) is None  # never deduped away
    assert merge.best_near_dup(cands, a + " ", 0.82) is not None  # a true restatement is
    # ...but the agent is shown the earlier figure, above the similar band's ceiling
    assert [c["item_no"] for c, _ in merge.similar_items(cands, b, floor=0.6, ceiling=0.82)] == [7]


def test_a_partial_ledger_key_identifies_nothing():
    schema = {"dedup_keys": ["date", "platform", "claim"]}
    full = {"date": "2026-10-05", "platform": "reddit", "claim": "38% of citations"}
    assert dedup.derive_dedup_basis(schema, full, "line") == ("2026-10-05|reddit|38% of citations", True)
    # a partial key matches by text, but only among entries that share the parts it has
    partial = {"date": "2026-10-05", "platform": "reddit", "claim": None}
    assert dedup.derive_dedup_basis(schema, partial, "the post text") == (
        "2026-10-05|reddit|the post text", False)
    assert dedup.key_scope(schema, partial) == {"date": "2026-10-05", "platform": "reddit"}
    assert dedup.key_scope(schema, full) == {} and dedup.key_scope(schema, {}) == {}
