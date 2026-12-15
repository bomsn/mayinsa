"""Small deterministic helpers for token budgeting and item rendering."""

from __future__ import annotations


def estimate_tokens(text: str) -> int:
    """Cheap, model-agnostic token estimate: ~4 ASCII characters per token, and every
    other character a token of its own (CJK and most symbols cost about one each, so
    counting them at 4 per token would let a page run ~3x over its budget)."""
    other = len(text) - len(text.encode("ascii", "ignore"))
    return max(1, (len(text) - other + 3) // 4 + other)

