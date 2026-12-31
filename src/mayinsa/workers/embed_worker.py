"""Opt-in embed worker: keeps a vector in fg_embeddings for every live version.

Decoupled from writes so a remember() never blocks on the embedder. What was saved before
embeddings were switched on, or under another model, gets its vector here too. No-op unless
embeddings are enabled. Requires the [pgvector] extra and optional_pgvector.sql.
"""

from __future__ import annotations

import time

from ..config import get_settings
from ..core import faults, tally
from ..db import tx

_WITHOUT_ONE = """
    SELECT m.id::text AS id, m.content FROM fg_memories m
    WHERE m.expired_at IS NULL AND m.embedding_status <> 'failed'
      AND NOT EXISTS (SELECT 1 FROM fg_embeddings e WHERE e.memory_id = m.id AND e.model = %s)
    ORDER BY m.recorded_at, m.id
    LIMIT %s
"""
# From the memory's own row: one that was erased in the meantime gets no vector.
_KEEP = """
    INSERT INTO fg_embeddings (memory_id, model, embedding)
    SELECT id, %s, %s::vector FROM fg_memories WHERE id = %s
    ON CONFLICT (memory_id) DO UPDATE
        SET embedding = EXCLUDED.embedding, model = EXCLUDED.model, created_at = now()
"""


def run_once(batch: int = 50) -> int:
    settings = get_settings()
    if not settings.embeddings_enabled:
        return 0
    from ..relevance import embedder

    model = settings.embed_model
    with tx() as cur:
        cur.execute(_WITHOUT_ONE, (model, batch))
        rows = cur.fetchall()
    if not rows:
        return 0
    # The model works outside of any transaction: it takes its time, and a version's content
    # never changes. Without a model nothing is marked as failed, and the next pass tries again.
    embedder.load(model)
    vectors: dict[str, str | None] = {}
    for row in rows:
        try:
            vectors[row["id"]] = embedder.vector_of(model, row["content"])
        except Exception as e:
            faults.report(faults.Fault.EMBEDDING, e)
            vectors[row["id"]] = None
    with tx() as cur:
        for memory_id, vector in vectors.items():
            if vector is not None:
                cur.execute(_KEEP, (model, vector, memory_id))
            cur.execute("UPDATE fg_memories SET embedding_status = %s WHERE id = %s",
                        ("failed" if vector is None else "ready", memory_id))
    return sum(vector is not None for vector in vectors.values())


def run_forever(interval: float = 2.0, max_backoff: float = 60.0) -> None:
    import logging

    log = logging.getLogger(__name__)
    backoff = interval
    while True:
        try:
            n = run_once()
            tally.write_all(faults.tally)
            backoff = interval  # reset after a clean pass
            if n == 0:
                time.sleep(interval)
        except Exception as e:
            # Never let a transient DB/embedder error kill the drain loop.
            faults.report(faults.Fault.EMBEDDING, e)
            tally.write_all(faults.tally)
            log.warning("embed_worker pass failed; backing off %.0fs", backoff)
            time.sleep(backoff)
            backoff = min(backoff * 2, max_backoff)


if __name__ == "__main__":
    run_forever()
