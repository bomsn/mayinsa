"""Opt-in semantic backend: pgvector cosine search hybrid-merged with pg_text.

Semantic is ADDITIVE (reciprocal rank fusion), never replacing the deterministic
floor — if the embedder is unavailable, we degrade to pg_text alone. A stateless embed
worker fills fg_embeddings, so a remember() never blocks on the embedder.
"""

from __future__ import annotations

import psycopg

from ..config import Settings
from ..core import faults
from .base import RelevanceBackend, ScoredId
from .pg_text import PgTextBackend

_RRF_K = 60  # standard reciprocal-rank-fusion constant


def _rrf(rankings: list[list[str]]) -> dict[str, float]:
    scores: dict[str, float] = {}
    for ranking in rankings:
        for rank, mid in enumerate(ranking):
            scores[mid] = scores.get(mid, 0.0) + 1.0 / (_RRF_K + rank + 1)
    return scores


class PgVectorBackend(RelevanceBackend):
    name = "pgvector"
    supports_semantic = True

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._text = PgTextBackend()

    def _vector_of(self, query: str) -> str | None:
        """None when there is no embedder: retrieval goes on with pg_text, and never crashes."""
        try:
            from . import embedder

            return embedder.vector_of(self.settings.embed_model, query)
        except Exception as e:
            faults.report(faults.Fault.EMBEDDING, e)
            return None

    def warm(self) -> None:
        self._vector_of("the first question")

    def on_write(self, cur: psycopg.Cursor, memory_id: str, content: str) -> None:
        # Decouple embedding from the write: mark pending, let the worker fill it.
        cur.execute(
            "UPDATE fg_memories SET embedding_status = 'pending' WHERE id = %s",
            (memory_id,),
        )

    def _vector_search(
        self,
        cur: psycopg.Cursor,
        *,
        project_id: str,
        niche_ids: list[str] | None,
        type_ids: list[str],
        query: str,
        limit: int,
        statuses: list[str] | None = None,
    ) -> list[str]:
        qvec = self._vector_of(query)
        if qvec is None:
            return []
        if niche_ids is None:
            niche_clause = ""
        elif niche_ids:
            niche_clause = "AND (m.niche_id = ANY(%(niche_ids)s) OR m.niche_id IS NULL)"
        else:
            niche_clause = "AND m.niche_id IS NULL"
        # Every vector in scope is compared, with no index for the nearest ones: such an index
        # looks among everybody's first and is filtered after, so a full project would hide what
        # a small one holds. Something is always nearest, so a hit also has to be near enough.
        cur.execute(
            f"""
            SELECT m.id::text AS id
            FROM fg_embeddings e
            JOIN fg_memories m ON m.id = e.memory_id
            WHERE m.project_id = %(project_id)s
              AND e.model = %(model)s
              AND e.embedding <=> %(qvec)s::vector <= %(farthest)s
              AND m.type_id = ANY(%(type_ids)s)
              AND m.expired_at IS NULL AND m.tier = 'active'
              {niche_clause}
              {"AND m.status = ANY(%(statuses)s)" if statuses is not None else ""}
            ORDER BY e.embedding <=> %(qvec)s::vector, m.id
            LIMIT %(limit)s
            """,
            {
                "project_id": project_id,
                "type_ids": type_ids,
                "niche_ids": niche_ids or [],
                "qvec": qvec,
                "model": self.settings.embed_model,
                "farthest": 1 - self.settings.embed_min_similarity,
                "statuses": statuses,
                "limit": limit,
            },
        )
        return [r["id"] for r in cur.fetchall()]

    def search(
        self,
        cur: psycopg.Cursor,
        *,
        project_id: str,
        niche_ids: list[str] | None,
        type_ids: list[str],
        query: str,
        limit: int,
        include_superseded: bool = False,
        statuses: list[str] | None = None,
    ) -> list[ScoredId]:
        # Superseded versions come from the text ranking only; embeddings cover live rows.
        text_hits = self._text.search(
            cur,
            project_id=project_id,
            niche_ids=niche_ids,
            type_ids=type_ids,
            query=query,
            limit=limit * 2,
            include_superseded=include_superseded,
            statuses=statuses,
        )
        text_ids = [h.memory_id for h in text_hits]
        vec_ids = self._vector_search(
            cur,
            project_id=project_id,
            niche_ids=niche_ids,
            type_ids=type_ids,
            query=query,
            limit=limit * 2,
            statuses=statuses,
        )
        if not vec_ids:
            return text_hits[:limit]
        fused = _rrf([text_ids, vec_ids])
        top = sorted(fused.items(), key=lambda kv: kv[1], reverse=True)[:limit]
        if not top:
            return []
        peak = top[0][1] or 1.0
        return [ScoredId(mid, round(score / peak, 4)) for mid, score in top]
