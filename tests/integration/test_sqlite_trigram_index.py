"""The SQLite store's trigram index finds exactly the rows pg_trgm's `%` admits.

A row can reach similarity 0.3 only by sharing 3/10 of the query's trigrams, so the
store asks its trigram index for those rows and scores only them. If that bound were
wrong, a near-duplicate would go unnoticed and a search would miss a match, silently.
This compares the index's candidates with a brute-force score of every row, over texts
built to stress the bound: short words (whose only trigrams are padded ones), one
letter, repeats, punctuation, numbers, non-ASCII, near-copies and unrelated lines.
"""

from __future__ import annotations

import random

import pytest

from mayinsa.core import service, trigram
from mayinsa.store import get_store

pytestmark = pytest.mark.sqlite_only

_WORDS = ("a an ai ml x y go ok tl dr pricing tiers reddit launch café naïve über "
          "e-mail 2026-07-08 v2.0 data-drop identity=founderhandle r/aeo GA4 AEO "
          "the of to is it on posts weekly monthly citation citations cited cite").split()


def _texts(n: int, seed: int) -> list[str]:
    rng = random.Random(seed)
    out = []
    while len(out) < n:
        words = [rng.choice(_WORDS) for _ in range(rng.randint(1, 9))]
        out.append(" ".join(words).capitalize() + ".")
        if out and rng.random() < 0.3:  # near-copies: one word changed
            near = out[-1].split()
            near[rng.randrange(len(near))] = rng.choice(_WORDS)
            out.append(" ".join(near))
    return list(dict.fromkeys(out))[:n]


def test_the_index_admits_exactly_what_similarity_admits(project):
    service.create_type(project, "note", kind="note")
    stored = []
    for text in _texts(260, seed=5):
        r = service.remember(project=project, niche=None, type="note", content=text,
                             allow_meta=True)
        if r.status.value == "stored":
            stored.append(text)
    queries = _texts(120, seed=6) + ["ai", "a", "x y", "ML", "café", "2026-07-08", "!!!", ""]
    with get_store().read() as tx:
        pid = tx.project(project)["id"]
        tid = tx.type(pid, "note")["id"]
        for q in queries:
            expected = {t for t in stored if trigram.similarity(t, q) >= 0.3}
            found = {r["content"] for r in tx.similar_candidates(pid, tid, q, 10**6)}
            assert found == expected, q
    assert len(stored) > 200


def test_a_row_sharing_only_the_querys_commonest_trigrams_is_still_found(project):
    """The edge of the bound: a row that shares exactly k = ceil(3a/10) of the query's
    trigrams, all of them the most common in the file. Leaving out the k - 1 commonest
    still leaves one of its trigrams to find it by; leaving out one more would lose it."""
    service.create_type(project, "note", kind="note")
    row = "Zyxwq kept."
    shared = trigram.trigrams(row)

    def k(text: str) -> int:
        return (3 * len(trigram.trigrams(text)) + 9) // 10

    query = row
    for word in "b c d f g h j l m n r s t v".split():  # each one-letter word adds 2
        if k(query) == len(shared):  # widened until the row holds exactly k of them
            break
        query = f"{query} {word}"
    a = len(trigram.trigrams(query))
    assert shared <= trigram.trigrams(query) and len(shared) == (3 * a + 9) // 10
    assert trigram.similarity(row, query) >= 0.3  # it qualifies, at the edge
    target = service.remember(project=project, niche=None, type="note", content=row)
    for i in range(25):  # make the row's trigrams the file's most common
        service.remember(project=project, niche=None, type="note",
                         content=f"Zyxwq kept, filler line {i} about otters and herons.")
    with get_store().read() as tx:
        pid = tx.project(project)["id"]
        tid = tx.type(pid, "note")["id"]
        found = [r["id"] for r in tx.similar_candidates(pid, tid, query, 10**6)]
    assert target.id in found


def test_the_trigram_counts_follow_every_insert_and_delete(project):
    """Counts pick which posting lists a lookup reads; they stay equal to the index
    through a hard delete and a project's cascade."""
    from tests.sql import fetch_all, tx

    def drift():
        return fetch_all("SELECT c.trigram, c.n, (SELECT count(*) FROM fg_memory_trigrams t "
                         "WHERE t.trigram = c.trigram) AS actual FROM fg_trigram_counts c "
                         "WHERE c.n <> (SELECT count(*) FROM fg_memory_trigrams t "
                         "WHERE t.trigram = c.trigram)")

    service.create_type(project, "note", kind="note")
    made = [service.remember(project=project, niche=None, type="note", content=t)
            for t in ("Okapi pricing notes for the agency tier.",
                      "Okapi launch notes, second draft.", "Unrelated tapir line.")]
    service.update(made[1].item, project=project, content="Okapi launch notes, third draft.")
    assert drift() == []
    service.forget(made[0].item, project=project, force=True)  # a purge
    assert drift() == []
    other = f"{project}-gone"
    service.create_project(other)
    service.create_type(other, "note", kind="note")
    service.remember(project=other, niche=None, type="note", content="Okapi notes elsewhere.")
    with tx() as cur:
        cur.execute("DELETE FROM fg_projects WHERE slug = %s", (other,))  # cascades
    assert drift() == []
    assert fetch_all("SELECT 1 FROM fg_memory_trigrams t LEFT JOIN fg_memories m "
                     "ON m.seq = t.seq WHERE m.seq IS NULL") == []
