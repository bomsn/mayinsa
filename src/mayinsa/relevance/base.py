"""RelevanceBackend protocol + factory."""

from __future__ import annotations

from abc import ABC, abstractmethod

import psycopg

from ..config import Settings
from ..store.base import ScoredId

__all__ = ["RelevanceBackend", "ScoredId", "get_backend"]


class RelevanceBackend(ABC):
    name: str = "base"
    supports_semantic: bool = False

    @abstractmethod
    def on_write(self, cur: psycopg.Cursor, memory_id: str, content: str) -> None:
        """Persist any representation needed for search. pg_text: no-op."""

    @abstractmethod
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
        """Return scoped candidate memory ids ranked by normalized relevance; live rows
        only unless ``include_superseded``; only those statuses when ``statuses`` is set.

        ``niche_ids`` is the resolved scope set (path + ancestors); None/empty means
        search the whole project. Project-wide rows (niche_id IS NULL) are always
        eligible when a scope set is given."""

    def warm(self) -> None:
        """Makes ready before the first question what would keep it waiting. pg_text: nothing."""

    def health(self) -> dict:
        return {"backend": self.name, "semantic": self.supports_semantic}


def get_backend(settings: Settings) -> RelevanceBackend:
    backend = settings.relevance_backend
    if backend == "pgvector" and settings.embeddings_enabled:
        from .pgvector import PgVectorBackend

        return PgVectorBackend(settings)
    from .pg_text import PgTextBackend

    return PgTextBackend()
