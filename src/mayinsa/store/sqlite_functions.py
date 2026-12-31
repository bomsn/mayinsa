"""What the store's SQL calls that SQLite does not bring: Postgres has each of its own."""

from __future__ import annotations

from ..core import trigram


def similarity(a: str | None, b: str | None) -> float:
    return trigram.similarity(a or "", b or "")


def has_text(text: str | None, part: str) -> bool | None:
    """SQLite's own lower() and LIKE know the capitals of English only."""
    return None if text is None else part.lower() in text.lower()


FUNCTIONS = {"similarity": similarity, "has_text": has_text}
