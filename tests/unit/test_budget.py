"""Budget trimming: rules in force have their own cap and never share the token budget,
so neither starves the other; a rule the cap leaves out is held back (and named by the
pack), never silently lost."""

from __future__ import annotations

from mayinsa.core import budget
from mayinsa.models import DigestBlock, MemoryItem


def _item(i: str, text: str) -> MemoryItem:
    return MemoryItem(id=i, item=f"#{i}", type="t", text=text)


def _apply(pinned=(), digests=(), references=(), matches=(), *, budget_tokens=1000,
           max_rules=30, max_chars=6000):
    return budget.apply(pinned=list(pinned), digests=list(digests), references=list(references),
                        matches=list(matches), budget=budget_tokens, max_rules=max_rules,
                        max_chars=max_chars)


def test_matches_are_trimmed_first():
    digests = [DigestBlock(type="d", n=1, total=1, items=[_item("d1", "recent entry")])]
    matches = [_item("m1", "a long on-query match " * 20)]
    res = _apply([_item("p1", "pinned fact one")], digests, matches=matches, budget_tokens=20)
    assert [i.id for i in res.pinned] == ["p1"] and res.digests
    assert res.matches == [] and res.truncated is True


def test_everything_fits_when_budget_ample():
    res = _apply([_item("p1", "short")],
                 [DigestBlock(type="d", n=1, total=1, items=[_item("d1", "short")])],
                 matches=[_item("m1", "short")])
    assert len(res.pinned) == 1 and len(res.matches) == 1
    assert res.held_back == [] and res.truncated is False


def test_overflowing_digest_does_not_drop_later_blocks():
    small = DigestBlock(type="a", n=1, total=1, items=[_item("a1", "short")])
    big = DigestBlock(type="b", n=3, total=3, items=[_item(f"b{i}", "x" * 100) for i in range(3)])
    later = DigestBlock(type="c", n=1, total=1, items=[_item("c1", "ok")])

    def cost(block, n):  # what n lines of a block cost as the agent reads them
        head = DigestBlock(type=block.type, n=n, total=block.total, items=[])
        return (budget.estimate_tokens(budget.render.digest_header(head)) + 2
                + sum(budget.line_tokens(i, show_type=False) for i in block.items[:n]))

    # room for all of a and c, but only one line of b (its second line would not fit)
    room = cost(small, 1) + cost(big, 1) + cost(later, 1) + 5
    assert cost(big, 2) - cost(big, 1) > 5
    res = _apply(digests=[small, big, later], budget_tokens=room)
    kept = {d.type: d for d in res.digests}
    assert kept["a"].n == 1
    assert kept["b"].n == 1 and kept["b"].total == 3  # head kept, total still honest
    assert kept["c"].n == 1  # still fits after the partial block
    assert res.truncated is True


def test_rules_are_capped_by_count_and_held_back_in_order():
    pinned = [_item(f"p{i}", f"Rule {i} applies.") for i in range(40)]
    res = _apply(pinned, max_rules=30)
    assert [i.id for i in res.pinned] == [f"p{i}" for i in range(30)]
    assert [i.id for i in res.held_back] == [f"p{i}" for i in range(30, 40)]
    assert res.held_by == {budget.RULE_CAP}


def test_rules_are_capped_by_characters_and_smaller_ones_still_fit():
    pinned = [_item("p0", "a" * 3000), _item("p1", "b" * 2500), _item("p2", "c" * 1000),
              _item("p3", "d" * 400)]
    res = _apply(pinned, max_chars=6000)
    assert [i.id for i in res.pinned] == ["p0", "p1", "p3"]  # 5,924 characters of lines
    assert [i.id for i in res.held_back] == ["p2"] and res.held_by == {budget.CHAR_CAP}


def test_rules_and_records_never_compete_for_the_budget():
    """The live-production failure: 41 rules over the budget dropped every record. Here
    the rules fill their own cap and the records still get the whole budget."""
    pinned = [_item(f"p{i}", "A long standing rule about brand voice and claims. " * 6)
              for i in range(41)]
    digests = [DigestBlock(type="ledger", n=3, total=18,
                           items=[_item(f"d{i}", "Posted the teardown on r/SaaS.") for i in range(3)])]
    matches = [_item("m1", "Karma gates first-comment links.")]
    small = _apply(pinned, digests, matches=matches, budget_tokens=100)
    large = _apply(pinned, digests, matches=matches, budget_tokens=100_000)
    assert [i.id for i in small.pinned] == [i.id for i in large.pinned]  # budget-independent
    assert 0 < len(small.pinned) < 41 and len(small.pinned) + len(small.held_back) == 41
    assert small.digests[0].n == 3 and [m.id for m in small.matches] == ["m1"]


def test_budget_zero_means_rules_only():
    res = _apply([_item("p0", "Rule zero.")],
                 [DigestBlock(type="d", n=1, total=1, items=[_item("d1", "recent entry")])],
                 budget_tokens=0)
    assert [i.id for i in res.pinned] == ["p0"] and res.digests == [] and res.truncated is True


def test_a_rule_costs_its_whole_line_provenance_included():
    """The cap bounds what the pack prints (a session-start hook's output is capped), so
    a rule costs its line: number, type, text, reason marker and provenance tag."""
    from datetime import UTC, datetime

    from mayinsa.core import render

    tagged = MemoryItem(id="a", item="#1", type="decision", text="x" * 50, origin="user",
                        saved_at=datetime(2026, 10, 3, tzinfo=UTC), client="claude-code",
                        body_chars=9)
    line = render.pack_line(tagged, rule=True)
    assert line == "#1 decision: " + "x" * 50 + " +why [user 2026-10-03 via claude-code]"
    # counted with its line break: what the rules section really holds
    assert [i.id for i in _apply([tagged], max_chars=len(line) + 1).pinned] == ["a"]
    short = _apply([tagged], max_chars=len(line))
    assert short.pinned == [] and [i.id for i in short.held_back] == ["a"]
    assert short.held_by == {budget.CHAR_CAP}
    # a held-back rule is named by what it says; its provenance is not part of the label
    assert render.held_label(tagged) == '#1 decision "' + "x" * 50 + '"'
