"""The token estimate that every budget (pack, list pages) is measured with."""

from __future__ import annotations

from mayinsa.core.ranking import estimate_tokens


def test_ascii_counts_about_four_characters_per_token():
    assert estimate_tokens("abcd" * 10) == 10
    assert estimate_tokens("") == 1


def test_every_other_character_counts_as_a_token():
    # CJK and most symbols cost about a token each; at 4 per token a page of Chinese
    # notes ran ~3x over its budget
    assert estimate_tokens("漢字" * 10) == 20
    assert estimate_tokens("abcd—") == 2
