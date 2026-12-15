"""The trigram caches behind similarity(): exact scores, bounded memory, no text kept.

A long-running server scores texts against thousands of stored lines; the caches keep
each line's trigrams so a score is a set intersection. They must never change a score,
must stay within their budget whatever the texts' length, and must not hold the texts
themselves (a purged secret would otherwise live on in memory). DB-free.
"""

from __future__ import annotations

import random

from mayinsa.core import trigram


def _reference(a: str, b: str) -> float:
    ta, tb = trigram.trigrams(a), trigram.trigrams(b)
    if not ta or not tb:
        return 0.0
    common = len(ta & tb)
    return common / (len(ta) + len(tb) - common)


def test_cached_scores_equal_the_definition_both_ways():
    rng = random.Random(3)
    words = "a an ai café über naïve e-mail 2026-07-08 the posts weekly ß ǅ ﬁ ſ İ x".split()
    texts = [" ".join(rng.choice(words) for _ in range(rng.randint(0, 8))) for _ in range(300)]
    texts += ["", "!!!", "x" * 2000]
    for a in texts:
        for b in rng.sample(texts, 20):
            assert trigram.similarity(a, b) == _reference(a, b)
            assert trigram.similarity(b, a) == _reference(a, b)


def test_a_cache_stays_within_its_budget_and_holds_no_text():
    cache = trigram._Cache(500, lambda t: tuple(trigram.trigrams(t)))
    texts = [f"distinct line number {i} about otters, herons and kingfishers" for i in range(200)]
    for t in texts:
        cache.get(t)
        assert cache._used <= 500
    assert cache._used == sum(len(v) + 1 for v in cache._held.values())
    assert all(isinstance(k, bytes) and len(k) == 16 for k in cache._held)
    assert not any(t.encode() in b"".join(cache._held) for t in texts)
    # the most recently used survive; a hit moves to the end
    assert cache.get(texts[-1]) is cache._held[next(reversed(cache._held))]
    cache.clear()
    assert not cache._held and cache._used == 0


def test_forgetting_empties_both_caches():
    trigram.similarity("a line about the quokka key", "quokka key")
    trigram.forget_cached()
    assert not trigram._lines._held and not trigram._queries._held
