"""Default relevance backend: deterministic, ML-free.

Blends trigram similarity (reworded/typo-tolerant) with Postgres full-text ranking
(term-aware), both bounded to 0..1. Serves the on_query tail and drift detection.
"""

from __future__ import annotations

import psycopg

from ..store.sql import HISTORY_VISIBLE, websearch_text
from .base import RelevanceBackend, ScoredId

_W_TRGM = 0.5
_W_FTS = 0.5

# A push-first store wants OR-ish matching (any strong term), not websearch's AND —
# an agent's weak hint rarely contains every lexeme. We convert the parsed query's
# '&' (AND) to '|' (OR) so a partial term overlap still surfaces the memory.
# ts_rank_cd normalization flag 32 => rank / (rank + 1), a bounded 0..1 score.
# A long-form body counts at half the weight of the summary and never adds on top of
# it, so the score stays 0..1. greatest() skips a NULL rank (a row without a body);
# coalesce() makes a query with no lexemes (only stop words) rank by similarity alone,
# where every score used to be NULL and the order fell back to date.
# Any strong term, not all of them (see above). NULL when the query has no lexemes.
# %(terms)s is the query rebuilt by store.sql.websearch_text: websearch_to_tsquery reads
# a leading '-' as NOT, which in an any-term query matched every row without the word,
# so it is taken out first. A quoted span and a joined name (platform_source_shifts,
# 2026-07-08) stay phrases, so the row that holds them ranks first.
# The SQLite store builds the same query from the same words (store/sqlite.fts_query).
ANY_TERM_QUERY = ("nullif(replace(websearch_to_tsquery('english', %(terms)s)::text, '&', '|'), "
                  "'')::tsquery")


def terms(query: str) -> str:
    """The text ANY_TERM_QUERY parses for ``query``."""
    return websearch_text(query)

_SEARCH_SQL = """
SELECT id::text AS id,
       ({w_trgm} * similarity(m.content, %(q)s)
        + {w_fts} * coalesce(greatest(ts_rank_cd(m.search_tsv, oq.q, 32),
                                      0.5 * ts_rank_cd(m.body_tsv, oq.q, 32)), 0)) AS score
FROM fg_memories m
CROSS JOIN LATERAL (SELECT {any_term} AS q) oq
WHERE m.project_id = %(project_id)s
  AND m.type_id = ANY(%(type_ids)s)
  {live_clause}
  {niche_clause}
  {status_clause}
  AND (m.content %% %(q)s
       OR (oq.q IS NOT NULL AND (m.search_tsv @@ oq.q OR m.body_tsv @@ oq.q)))
ORDER BY score DESC, m.recorded_at DESC, m.id
LIMIT %(limit)s
""".format(w_trgm=_W_TRGM, w_fts=_W_FTS, any_term=ANY_TERM_QUERY, niche_clause="{niche_clause}",
           live_clause="{live_clause}", status_clause="{status_clause}")

_LIVE = "AND m.expired_at IS NULL AND m.tier = 'active'"
_LIVE_OR_SUPERSEDED = "AND " + HISTORY_VISIBLE


class PgTextBackend(RelevanceBackend):
    name = "pg_text"
    supports_semantic = False

    def on_write(self, cur: psycopg.Cursor, memory_id: str, content: str) -> None:
        # search_tsv is a generated column; trigram index is maintained automatically.
        return None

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
        if not type_ids or not query.strip():
            return []
        # None = whole project; non-empty list = those niches + project-wide;
        # empty list = an explicit niche that doesn't exist yet -> project-wide only.
        if niche_ids is None:
            niche_clause = ""
        elif niche_ids:
            niche_clause = "AND (m.niche_id = ANY(%(niche_ids)s) OR m.niche_id IS NULL)"
        else:
            niche_clause = "AND m.niche_id IS NULL"
        sql = (_SEARCH_SQL.replace("{niche_clause}", niche_clause)
               .replace("{live_clause}", _LIVE_OR_SUPERSEDED if include_superseded else _LIVE)
               .replace("{status_clause}",
                        "AND m.status = ANY(%(statuses)s)" if statuses is not None else ""))
        cur.execute(
            sql,
            {
                "q": query,
                "terms": terms(query),
                "project_id": project_id,
                "type_ids": type_ids,
                "niche_ids": niche_ids or [],
                "statuses": statuses,
                "limit": limit,
            },
        )
        return [ScoredId(r["id"], float(r["score"] or 0.0)) for r in cur.fetchall()]
