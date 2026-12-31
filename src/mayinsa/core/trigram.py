"""pg_trgm's similarity(), in pure Python.

Near-duplicate and candidate thresholds must mean the same thing on every store, so
scoring happens here and SQL only prefilters. This mirrors pg_trgm's defaults exactly:
lowercase; words are runs of alphanumeric characters (underscore and punctuation
separate words); each word is padded with two spaces before and one after; the trigram
sets are compared as |A ∩ B| / |A ∪ B|. tests/integration/test_trigram_parity.py holds
it to Postgres' own answers.
"""

from __future__ import annotations

import hashlib
import re
import sys
import threading
from collections import OrderedDict
from collections.abc import Callable
from typing import Generic, TypeVar

_WORD = re.compile(r"[^\W_]+")

T = TypeVar("T", tuple, frozenset)


def trigrams(text: str) -> frozenset[str]:
    grams: set[str] = set()
    for word in _WORD.findall(text.lower()):
        padded = f"  {word} "
        grams.update(padded[i:i + 3] for i in range(len(padded) - 2))
    return frozenset(grams)


class _Cache(Generic[T]):
    """Texts' trigrams, kept while they fit a budget of trigram slots (memory grows with
    the trigrams held, not with how many texts), least recently used out first. Keyed by
    a digest of the text, so the cache holds no text; ``clear`` empties it (a purge
    calls it, so a hard-deleted text leaves no trace here either). Thread-safe: the
    server scores on several worker threads."""

    def __init__(self, budget: int, make: Callable[[str], T]) -> None:
        self._budget, self._make = budget, make
        self._held: OrderedDict[bytes, T] = OrderedDict()
        self._used = 0
        self._lock = threading.Lock()

    def get(self, text: str) -> T:
        key = hashlib.blake2b(text.encode("utf-8", "surrogatepass"), digest_size=16).digest()
        with self._lock:
            found = self._held.get(key)
            if found is not None:
                self._held.move_to_end(key)
                return found
        value = self._make(text)
        with self._lock:
            if key not in self._held:
                self._held[key] = value
                self._used += len(value) + 1
                while self._used > self._budget:
                    _, old = self._held.popitem(last=False)
                    self._used -= len(old) + 1
        return value

    def clear(self) -> None:
        with self._lock:
            self._held.clear()
            self._used = 0


# A search or a write scores one text against many stored lines (on a SQLite store,
# every candidate the trigram index finds), and the same lines come back call after
# call; computing a line's trigrams is most of a score's cost. A line is kept as a tuple
# of interned strings (about a tenth of a frozenset's memory: 22 MB against 232 MB for
# 20,000 short lines); 4,000,000 slots bound it near 50 MB whatever the texts' length.
# The other side of a score (the query) is a set, and few are in use at a time.
_lines: _Cache[tuple] = _Cache(4_000_000, lambda t: tuple(sys.intern(g) for g in trigrams(t)))
_queries: _Cache[frozenset] = _Cache(200_000, trigrams)


def similarity(a: str, b: str) -> float:
    line, query = _lines.get(a), _queries.get(b)
    if not line or not query:
        return 0.0
    common = len(query.intersection(line))
    return common / (len(line) + len(query) - common)


def forget_cached() -> None:
    """Drop every cached trigram set (after a hard delete: nothing purged stays here)."""
    _lines.clear()
    _queries.clear()
