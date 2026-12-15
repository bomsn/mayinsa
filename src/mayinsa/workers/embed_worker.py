"""Opt-in embed worker: drains embedding_status='pending' into fg_embeddings.

Decoupled from writes so a remember() never blocks on the embedder. No-op unless
embeddings are enabled. Requires the [pgvector] extra and the 0002 migration.
"""

from __future__ import annotations

import time

from ..config import get_settings
from ..db import tx


def run_once(batch: int = 50) -> int:
    settings = get_settings()
    if not settings.embeddings_enabled:
        return 0
    from ..relevance.embedder import LocalEmbedder, to_pgvector_literal

    embedder = LocalEmbedder(settings.embed_model, settings.embed_dim)
    processed = 0
    with tx() as cur:
        cur.execute(
            """
            SELECT id::text AS id, content FROM fg_memories
            WHERE embedding_status = 'pending'
            ORDER BY recorded_at ASC
            LIMIT %s
            FOR UPDATE SKIP LOCKED
            """,
            (batch,),
        )
        rows = cur.fetchall()
        for r in rows:
            try:
                vec = to_pgvector_literal(embedder.embed_one(r["content"]))
                with cur.connection.transaction():
                    cur.execute(
                        """
                        INSERT INTO fg_embeddings (memory_id, model, embedding)
                        VALUES (%s, %s, %s::vector)
                        ON CONFLICT (memory_id) DO UPDATE
                            SET embedding = EXCLUDED.embedding, model = EXCLUDED.model, created_at = now()
                        """,
                        (r["id"], settings.embed_model, vec),
                    )
                    cur.execute(
                        "UPDATE fg_memories SET embedding_status = 'ready' WHERE id = %s", (r["id"],)
                    )
                processed += 1
            except Exception:
                cur.execute(
                    "UPDATE fg_memories SET embedding_status = 'failed' WHERE id = %s", (r["id"],)
                )
    return processed


def run_forever(interval: float = 2.0, max_backoff: float = 60.0) -> None:
    import logging

    log = logging.getLogger(__name__)
    backoff = interval
    while True:
        try:
            n = run_once()
            backoff = interval  # reset after a clean pass
            if n == 0:
                time.sleep(interval)
        except Exception:
            # Never let a transient DB/embedder error kill the drain loop.
            log.exception("embed_worker pass failed; backing off %.0fs", backoff)
            time.sleep(backoff)
            backoff = min(backoff * 2, max_backoff)


if __name__ == "__main__":
    run_forever()
