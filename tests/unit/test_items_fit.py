"""A page is the largest prefix that fits its budget, found without rendering the rest.

``items._fit`` reads lines only while they could still fit and searches among those;
these cases check it against every possible page, built the way it builds them."""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta

import pytest

from mayinsa.core import items
from mayinsa.models import ItemPage, ListedItem

_AT = datetime(2026, 3, 1, tzinfo=UTC)


def _entries(n: int, seed: int) -> list[ListedItem]:
    rng = random.Random(seed)
    words = ["plan", "idea", "ship", "trial", "digest", "größe", "東京", "x" * 30]
    return [ListedItem(item=f"#{i}", item_no=i, id=f"v{i}", type="idea", kind="item",
                       status="open", summary=" ".join(rng.choice(words)
                                                       for _ in range(rng.randint(1, 60))),
                       touched_at=_AT, age_days=0, origin="user", saved_at=_AT)
            for i in range(1, n + 1)]


def _similar_for(seed: int):
    rng = random.Random(seed)
    return lambda nos: {n: [f"#{rng.randint(1, 999)}" for _ in range(rng.randint(0, 4))]
                        for n in nos if rng.random() < 0.3}


def _build(entries: list[ListedItem], lines: list[str], cursor: str | None) -> ItemPage:
    return ItemPage(project="p", total=10_000, returned=len(entries), next_cursor=cursor,
                    format=items.FORMAT, items=lines, entries=entries)


def _render(e: ListedItem) -> str:
    return items.line(e, max_summary=items.LIST_SUMMARY_CHARS)


def _best(entries: list[ListedItem], similar: dict, budget: int) -> int:
    """Every page size tried: the largest that fits, at least one."""
    for e in entries:
        e.similar = similar.get(e.item_no) or []
    lines = [_render(e) for e in entries]
    best = 1
    for n in range(1, len(entries) + 1):
        cursor = (items._encode_cursor("f", (0, -entries[n - 1].item_no), 0)
                  if n < len(entries) else None)
        if items.rendered_tokens(_build(entries[:n], lines[:n], cursor)) <= budget:
            best = n
    return best


@pytest.mark.parametrize("seed", range(40))
def test_the_page_is_the_largest_that_fits(seed):
    rng = random.Random(seed)
    n = rng.randint(1, 120)
    budget = rng.choice([items.MIN_PAGE_TOKENS, 700, 1500, 3000, 20000])
    entries = _entries(n, seed)
    # the similar marks the page reads, recorded so the brute force sees the same ones
    seen: dict[int, list[str]] = {}
    pick = _similar_for(seed)

    def similar(nos):
        found = pick(nos)
        seen.update(found)
        return found

    source = iter([((0, -e.item_no), e) for e in entries])
    page = items._fit(source, budget, "f", 0, _render, similar, _build)
    assert page.returned == _best(_entries(n, seed), seen, budget)
    assert [e.item_no for e in page.entries] == list(range(1, page.returned + 1))
    assert (page.next_cursor is None) == (page.returned == n)


def test_lines_past_the_budget_are_never_rendered():
    entries = _entries(5000, seed=1)
    rendered = []

    def render(e):
        rendered.append(e.item_no)
        return _render(e)

    page = items._fit(iter([((0, -e.item_no), e) for e in entries]), 2000, "f", 0, render,
                      lambda nos: {}, _build)
    # the candidates once, then again with their marks: a page's worth, not the listing
    assert page.returned < len(set(rendered)) <= page.returned * 3
    assert len(set(rendered)) < 200


def test_one_line_over_the_budget_is_still_a_page_and_says_what_follows():
    long = _entries(3, seed=2)
    for e in long:
        e.summary = "word " * 400
    page = items._fit(iter([((0, -e.item_no), e) for e in long]), items.MIN_PAGE_TOKENS, "f",
                      0, lambda e: items.line(e), lambda nos: {}, _build)
    assert page.returned == 1 and page.next_cursor
    alone = items._fit(iter([((0, -long[0].item_no), long[0])]), items.MIN_PAGE_TOKENS, "f",
                       0, lambda e: items.line(e), lambda nos: {}, _build)
    assert alone.returned == 1 and alone.next_cursor is None


def test_microseconds_are_exact_where_a_float_rounds():
    base = datetime(2300, 3, 1, 12, 0, tzinfo=UTC)  # a float timestamp is exact until 2286
    off = [k for k in range(1, 2_000)
           if int((base + timedelta(microseconds=k)).timestamp() * 1_000_000)
           != (base - items._EPOCH) // timedelta(microseconds=1) + k]
    assert off  # the float way is wrong somewhere here
    for k in off[:50]:
        at = base + timedelta(microseconds=k)
        assert items._at(items._us(at)) == at
        assert items._us(at) == items._us(base) + k
    assert items._us(datetime(2300, 3, 1, 12, 0)) == items._us(base)  # naive = UTC
