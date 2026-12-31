"""The Postgres store: the server backend, and the one the shared/hosted service runs.

Every SQL statement the core needs lives here (accounts and OAuth are
server-only features with their own SQL, outside the seam). Postgres-specific strengths
stay: partial unique indexes resolve write races, ``FOR UPDATE`` serializes edits of one
row, and pg_trgm / full-text indexes prefilter and rank. Decisions stay in the core.

Slugs sort with COLLATE "C" (byte order), never the database's locale: a locale ignores
'-' and '/' at first, so 'brand-x' and 'branda' would swap places, and a list or a pack's
catalog would read differently on a SQLite store or another server.

Niche scoping takes two shapes, kept explicit because they differ on purpose:
  - surfacing scope (pinned, references, digests): ``niche_ids`` is the path plus its
    ancestors, always plus project-wide rows; an EMPTY list means project-wide only.
  - search scope (text_search): ``None`` means the whole project.
"""

from __future__ import annotations

import contextlib
import json
import uuid
from collections.abc import Iterator
from datetime import datetime
from typing import Any

import psycopg
from psycopg import errors as pg_errors
from psycopg.types.json import Json

from ..config import Settings
from ..db import cursor, tx
from ..db import snapshot as db_snapshot
from ..relevance.base import RelevanceBackend, get_backend
from .areas import AreaReads, AreaWrites
from .base import ItemScope, Row, ScoredId
from .checks import CheckReads
from .postgres_words import PgSpelling
from .room import RoomReads
from .rules import RuleReads
from .sql import (
    IN_FORCE,
    LINK_COLUMNS,
    LIVE_OF_TYPE,
    NICHE_COLUMNS,
    PROJECT_COLUMNS,
    PROVENANCE,
    TYPE_COLUMNS,
    VERSION_COLUMNS,
    WRITTEN_COLUMNS,
    child_of, keyset_after,
)

_RETRYABLE = (
    pg_errors.UniqueViolation,
    pg_errors.DeadlockDetected,
    pg_errors.SerializationFailure,
    pg_errors.LockNotAvailable,
    # A row the write referenced went away under it: an import recreated the project
    # with its file's ids (a writer waiting on the import's lock then meets the old id
    # gone), or a hard delete removed what it superseded. A retry reads by name again.
    # fg_number_item meets the same race first, as its STRICT lookups (the project's
    # counter, the predecessor's item) finding no row.
    pg_errors.ForeignKeyViolation,
    pg_errors.NoDataFound,
)

_JSON_COLUMNS = ("metadata", "fields")


# Only rules in force pin: a proposed (agent-inferred) or retired rule never reaches a
# pack's pinned block. Kinds without a lifecycle have no status and always qualify.


# An item row (base.py). touched_at is the later of the version's write and its last
# re-confirmation, so a status change or an edit (both new versions) counts as a touch.
_ITEM_SELECT = f"""
    m.id::text AS id, m.item_no, t.slug AS type, t.kind, m.status, m.content, m.fields,
    n.slug AS niche, m.expired_at IS NULL AS live,
    greatest(m.recorded_at, coalesce(m.last_touched_at, m.recorded_at)) AS touched_at,
    {PROVENANCE}
"""
_ITEM_FROM = ("fg_memories m JOIN fg_types t ON t.id = m.type_id "
              "LEFT JOIN fg_niches n ON n.id = m.niche_id")


def _ids_as_text(row: Row) -> Row:
    """The protocol's ids are strings (base.py). psycopg returns uuid columns as UUID
    objects, and a UUID never equals its own string, so comparisons in the core would
    silently fail; normalize every row the store hands out."""
    return {k: str(v) if isinstance(v, uuid.UUID) else v for k, v in row.items()}


def _surfacing_niche_clause(niche_ids: list[str]) -> str:
    if niche_ids:
        return "AND (m.niche_id = ANY(%(niche_ids)s) OR m.niche_id IS NULL)"
    return "AND m.niche_id IS NULL"


class PgRead(PgSpelling, AreaReads, CheckReads, RuleReads, RoomReads):
    """One read on a Postgres cursor. ``cur`` is exposed for server-only callers
    that own Postgres-specific queries outside the seam."""

    def __init__(self, cur: psycopg.Cursor, backend: RelevanceBackend) -> None:
        self.cur = cur
        self._backend = backend

    def _one(self, sql: str, params: Any = None) -> Row | None:
        self.cur.execute(sql, params)
        row = self.cur.fetchone()
        return _ids_as_text(row) if row else None

    def _all(self, sql: str, params: Any = None) -> list[Row]:
        self.cur.execute(sql, params)
        return [_ids_as_text(r) for r in self.cur.fetchall()]

    _by_path = 'n.slug COLLATE "C"'

    def time_zone(self) -> str | None:
        return self._one("SELECT fg_workspace_time_zone() AS zone")["zone"]

    # ---- taxonomy ----------------------------------------------------------
    def project(self, slug: str) -> Row | None:
        return self._one("SELECT * FROM fg_projects WHERE slug = %s", (slug,))

    def projects_with_counts(self) -> list[Row]:
        return self._all(
            """
            SELECT p.slug, p.title, p.description,
                   (SELECT count(*) FROM fg_memories m
                    WHERE m.project_id = p.id AND m.expired_at IS NULL) AS memories
            FROM fg_projects p
            WHERE p.archived_at IS NULL
            ORDER BY p.slug COLLATE "C"
            """
        )

    def count_projects(self, *, exclude_slug: str = "global") -> int:
        row = self._one(
            "SELECT count(*) AS n FROM fg_projects WHERE archived_at IS NULL AND slug <> %s",
            (exclude_slug,),
        )
        return int(row["n"])

    def type(self, project_id: str, slug: str) -> Row | None:
        return self._one(
            "SELECT * FROM fg_types WHERE project_id = %s AND slug = %s", (project_id, slug)
        )

    def type_by_id(self, type_id: str) -> Row | None:
        return self._one("SELECT * FROM fg_types WHERE id = %s", (type_id,))

    def type_ids(self, project_id: str, *, policy: str | None = None,
                 slug: str | None = None, include_archived: bool = False) -> list[str]:
        sql = "SELECT id::text AS id FROM fg_types WHERE project_id = %s"
        params: list[Any] = [project_id]
        if policy:
            sql += " AND surfacing_policy = %s"
            params.append(policy)
        if not include_archived:
            sql += " AND archived_at IS NULL"
        if slug is not None:
            sql += " AND slug = %s"
            params.append(slug)
        return [r["id"] for r in self._all(sql, tuple(params))]

    def digest_types(self, project_id: str, slug: str | None) -> list[Row]:
        return self._all(
            "SELECT id::text AS id, slug, digest_n FROM fg_types "
            "WHERE project_id = %s AND surfacing_policy = 'digest' AND archived_at IS NULL "
            + ("AND slug = %s " if slug else "")
            + 'ORDER BY priority DESC, slug COLLATE "C", id',
            (project_id, slug) if slug else (project_id,),
        )

    def types_with_counts(self, project_id: str) -> list[Row]:
        return self._all(
            f"""
            SELECT t.slug, t.title, t.description, t.kind, t.surfacing_policy, t.merge_mode,
                   t.priority, t.digest_n, t.char_limit, t.subject_keys, count(m.id) AS count
            FROM fg_types t
            LEFT JOIN {LIVE_OF_TYPE}
            WHERE t.project_id = %s AND t.archived_at IS NULL
            GROUP BY t.id
            ORDER BY t.priority DESC, t.slug COLLATE "C"
            """,
            (project_id,),
        )

    # ---- memory lookups ------------------------------------------------------
    def live_id_by_hash(self, dedup_hash: bytes, *, exclude_id: str | None = None) -> str | None:
        sql = "SELECT id::text AS id FROM fg_memories WHERE dedup_hash = %s AND expired_at IS NULL"
        params: tuple = (dedup_hash,)
        if exclude_id:
            sql += " AND id <> %s"
            params += (exclude_id,)
        row = self._one(sql, params)
        return row["id"] if row else None

    def live_id_by_external_id(self, project_id: str, type_id: str, external_id: str) -> str | None:
        row = self._one(
            "SELECT id::text AS id FROM fg_memories "
            "WHERE project_id = %s AND type_id = %s AND external_id = %s AND expired_at IS NULL",
            (project_id, type_id, external_id),
        )
        return row["id"] if row else None

    def near_dup_candidates(self, project_id: str, type_id: str, niche_id: str | None,
                            content: str, limit: int) -> list[Row]:
        # `content % q` uses the gin_trgm_ops index: it admits rows with similarity >=
        # pg_trgm.similarity_threshold (0.3 by default), a superset of anything the
        # core's thresholds accept, so a true near-dup is never excluded. Ordering by
        # similarity keeps the best candidates within `limit` on a large bucket; the
        # core re-scores them with the identical Python port.
        return self._all(
            """
            SELECT id::text AS id, content, metadata
            FROM fg_memories
            WHERE project_id = %(project_id)s
              AND type_id = %(type_id)s
              AND niche_id IS NOT DISTINCT FROM %(niche_id)s
              AND expired_at IS NULL
              AND tier = 'active'
              AND content %% %(content)s
            ORDER BY similarity(content, %(content)s) DESC, recorded_at, id
            LIMIT %(limit)s
            """,
            {"content": content, "project_id": project_id, "type_id": type_id,
             "niche_id": niche_id, "limit": limit},
        )

    # ---- items ------------------------------------------------------------------
    def version(self, memory_id: str) -> Row | None:
        return self._one(
            "SELECT id::text AS id, project_id::text AS project_id, item_no, "
            "content, title, body, expired_at IS NULL AS live FROM fg_memories WHERE id = %s", (memory_id,))

    def item_head(self, project_id: str, item_no: int) -> Row | None:
        return self._one(
            "SELECT * FROM fg_memories WHERE project_id = %s AND item_no = %s "
            "AND expired_at IS NULL", (project_id, item_no))

    def item_heads(self, project_id: str, item_nos: list[int]) -> dict[int, Row]:
        if not item_nos:
            return {}
        rows = self._all(
            "SELECT * FROM fg_memories WHERE project_id = %s AND item_no = ANY(%s) "
            "AND expired_at IS NULL",
            (project_id, item_nos),
        )
        return {r["item_no"]: r for r in rows}

    def proposal_counts(self, since: datetime | None, *,
                        project_id: str | None = None) -> tuple[int, int]:
        where = ["p.archived_at IS NULL", "t.archived_at IS NULL", "t.kind = 'rule'",
                 "m.status = 'proposed'", "m.expired_at IS NULL", "m.tier = 'active'"]
        values: dict[str, Any] = {}
        if project_id is not None:
            where.append("m.project_id = %(p)s")
            values["p"] = project_id
        if since is None:
            recent_expr = "count(*)"
        else:
            recent_expr = "count(*) FILTER (WHERE m.recorded_at >= %(since)s)"
            values["since"] = since
        row = self._one(
            f"SELECT count(*) AS total, {recent_expr} AS recent "
            "FROM fg_memories m JOIN fg_types t ON t.id = m.type_id "
            "JOIN fg_projects p ON p.id = m.project_id "
            f"WHERE {' AND '.join(where)}",
            values,
        )
        return int(row["total"]), int(row["recent"])

    def link_target(self, project_id: str, item_no: int, kind: str) -> int | None:
        row = self._one(
            "SELECT to_item FROM fg_links WHERE project_id = %s AND from_item = %s "
            "AND kind = %s ORDER BY created_at DESC, to_item LIMIT 1",
            (project_id, item_no, kind))
        return row["to_item"] if row else None

    def similar_candidates(self, project_id: str, type_id: str, content: str,
                           limit: int) -> list[Row]:
        # Same prefilter as near_dup_candidates (pg_trgm admits >= 0.3, below any band
        # the core scores), across every niche: a restatement is often saved elsewhere.
        return self._all(
            f"""
            SELECT m.id::text AS id, m.item_no, m.content, m.niche_id::text AS niche_id,
                   {PROVENANCE}
            FROM fg_memories m
            WHERE m.project_id = %(project_id)s
              AND m.type_id = %(type_id)s
              AND m.expired_at IS NULL
              AND m.tier = 'active'
              AND m.content %% %(content)s
            ORDER BY similarity(m.content, %(content)s) DESC, m.recorded_at, m.id
            LIMIT %(limit)s
            """,
            {"content": content, "project_id": project_id, "type_id": type_id, "limit": limit},
        )

    # ---- complete reads ---------------------------------------------------------
    def now(self) -> datetime:
        return self._one("SELECT now() AS now")["now"]

    def listing_start(self) -> datetime:
        # A function with its owner's rights: `mayinsa_rls` may not see other transactions.
        return self._one("SELECT fg_oldest_xact_start() AS t")["t"]

    def project_by_id(self, project_id: str) -> Row | None:
        return self._one("SELECT * FROM fg_projects WHERE id = %s", (project_id,))

    def type_rows(self, project_id: str) -> list[Row]:
        return self._all("SELECT * FROM fg_types WHERE project_id = %s ORDER BY slug COLLATE \"C\"",
                         (project_id,))

    # ---- listings (keyset pages; core/items.py decides the order) ----------------
    def _scope(self, scope: ItemScope) -> tuple[str, dict]:
        where = ["m.project_id = %(p)s", "m.type_id = ANY(%(types)s)",
                 "m.expired_at IS NULL", "m.tier = 'active'"]
        values: dict[str, Any] = {"p": scope.project_id, "types": scope.type_ids}
        if scope.root_only:
            where.append("m.niche_id IS NULL")
        elif scope.niche_ids is not None:
            where.append("m.niche_id = ANY(%(niches)s)")
            values["niches"] = scope.niche_ids
        if scope.statuses is not None:
            where.append("m.status = ANY(%(statuses)s)")
            values["statuses"] = scope.statuses
        if scope.not_statuses:
            where.append("(m.status IS NULL OR NOT (m.status = ANY(%(not_statuses)s)))")
            values["not_statuses"] = scope.not_statuses
        if scope.agent is not None:
            where.append("m.agent = %(agent)s")
            values["agent"] = scope.agent
        if scope.since is not None:
            where.append("m.recorded_at >= %(since)s")
            values["since"] = scope.since
        return " AND ".join(where), values

    def _score(self, field: str | None) -> str:
        """The score a ranking orders by (NULL: unscored), as kinds.roi computes it: whole
        numbers impact x confidence / effort with effort above zero; or a typed field's
        number."""
        if field is None:
            # a JSON number written as a whole number (a string of digits is not a score)
            ints = " AND ".join(f"jsonb_typeof(m.fields->'{f}') = 'number' "
                                f"AND (m.fields->>'{f}') ~ '^-?[0-9]+$'"
                                for f in ("impact", "effort", "confidence"))
            # nested CASE: the casts run only once the values are known to be whole numbers
            # (an AND's operands may be evaluated in any order)
            return (f"CASE WHEN {ints} THEN CASE WHEN (m.fields->>'effort')::float8 > 0 THEN "
                    "(m.fields->>'impact')::float8 * (m.fields->>'confidence')::float8 "
                    "/ (m.fields->>'effort')::float8 END END")
        return ("CASE WHEN jsonb_typeof(m.fields->%(field)s) = 'number' "
                "THEN (m.fields->>%(field)s)::float8 END")

    def _order_expr(self, name: str, field: str | None) -> str:
        return {"item_no": "m.item_no",
                "touched": "greatest(m.recorded_at, coalesce(m.last_touched_at, m.recorded_at))",
                "saved": "m.recorded_at",
                "unscored": f"(CASE WHEN ({self._score(field)}) IS NULL THEN 1 ELSE 0 END)",
                "score": f"coalesce(({self._score(field)}), 0)",
                "group_type": 't.slug COLLATE "C"', "group_kind": 't.kind COLLATE "C"',
                "group_status": "coalesce(m.status, '') COLLATE \"C\"",
                "group_niche": "coalesce(n.slug, '') COLLATE \"C\"",
                "group_agent": "coalesce(m.agent, '') COLLATE \"C\""}[name]

    def item_tally(self, scope: ItemScope, field: str | None) -> list[Row]:
        if not scope.type_ids:
            return []
        where, values = self._scope(scope)
        return self._all(
            f"""
            SELECT m.type_id::text AS type_id, m.status, n.slug AS niche, m.agent,
                   ({self._score(None)}) IS NOT NULL AS roi_scored,
                   {f"({self._score(field)}) IS NOT NULL" if field else "false"} AS field_scored,
                   count(*) AS n
            FROM fg_memories m LEFT JOIN fg_niches n ON n.id = m.niche_id
            WHERE {where}
            GROUP BY 1, 2, 3, 4, 5, 6
            ORDER BY 1, 2, 3, 4, 5, 6
            """, {**values, "field": field})

    def item_rows(self, scope: ItemScope, *, changed: bool, began: datetime,
                  order: list[tuple[str, bool]], after: list | None, field: str | None,
                  limit: int) -> list[Row]:
        if not scope.type_ids:
            return []
        where, values = self._scope(scope)
        touched = self._order_expr("touched", None)
        columns = [(self._order_expr(name, field), desc) for name, desc in order]
        keyset, keys = (keyset_after(columns, after, lambda k: f"%({k})s")
                        if after is not None else ("true", {}))
        return self._all(
            f"""
            SELECT {_ITEM_SELECT}
            FROM {_ITEM_FROM}
            WHERE {where} AND {touched} {'>=' if changed else '<'} %(began)s AND {keyset}
            ORDER BY {', '.join(f"{c} {'DESC' if d else 'ASC'}" for c, d in columns)}
            LIMIT %(limit)s
            """, {**values, **keys, "began": began, "limit": limit, "field": field})

    def scored_times(self, scope: ItemScope, field: str | None) -> list[str | None]:
        if not scope.type_ids:
            return []
        where, values = self._scope(scope)
        rows = self._all("SELECT CASE WHEN jsonb_typeof(m.fields->'scored_at') = 'string' "
                         "THEN m.fields->>'scored_at' END AS scored FROM fg_memories m "
                         f"WHERE {where} AND ({self._score(field)}) IS NOT NULL",
                         {**values, "field": field})
        return [r["scored"] for r in rows]

    def merged_into(self, project_id: str, item_no: int) -> list[int]:
        rows = self._all(
            "SELECT from_item FROM fg_links WHERE project_id = %s AND to_item = %s "
            "AND kind = 'merged_into' ORDER BY from_item", (project_id, item_no))
        return [r["from_item"] for r in rows]

    def links_of(self, project_id: str, item_nos: list[int]) -> list[Row]:
        if not item_nos:
            return []
        return self._all(
            """
            SELECT l.from_item, l.to_item, l.kind,
                   EXISTS (SELECT 1 FROM fg_memories f WHERE f.project_id = l.project_id
                           AND f.item_no = l.from_item AND f.expired_at IS NULL) AS from_live,
                   EXISTS (SELECT 1 FROM fg_memories o WHERE o.project_id = l.project_id
                           AND o.item_no = l.to_item AND o.expired_at IS NULL) AS to_live
            FROM fg_links l
            WHERE l.project_id = %(project_id)s
              AND (l.from_item = ANY(%(items)s) OR l.to_item = ANY(%(items)s))
            ORDER BY l.created_at, l.from_item, l.to_item, l.kind
            """,
            {"project_id": project_id, "items": item_nos},
        )

    def item_versions(self, project_id: str, item_no: int) -> list[Row]:
        return self._all(
            "SELECT * FROM fg_memories WHERE project_id = %s AND item_no = %s "
            "ORDER BY recorded_at, id", (project_id, item_no))

    # ---- surfacing reads -------------------------------------------------------
    def pinned(self, project_id: str, niche_ids: list[str], type_slug: str | None) -> list[Row]:
        return self._all(
            f"""
            SELECT m.id::text AS id, m.item_no, t.slug AS type, m.content, m.title, n.slug AS niche,
                   {PROVENANCE}, t.priority, m.salience, m.valid_from
            FROM fg_memories m
            JOIN fg_types t ON t.id = m.type_id
            LEFT JOIN fg_niches n ON n.id = m.niche_id
            WHERE m.project_id = %(project_id)s
              AND t.surfacing_policy = 'always' AND {IN_FORCE}
              AND m.expired_at IS NULL AND m.tier = 'active'
              {_surfacing_niche_clause(niche_ids)}
              {"AND t.slug = %(type_slug)s" if type_slug else ""}
            ORDER BY t.priority DESC, m.salience DESC, m.valid_from DESC, m.id
            """,
            {"project_id": project_id, "niche_ids": niche_ids, "type_slug": type_slug},
        )

    def global_pinned(self, global_slug: str) -> list[Row]:
        return self._all(
            f"""
            SELECT m.id::text AS id, m.item_no, t.slug AS type, m.content, m.title,
                   {PROVENANCE}, t.priority, m.salience, m.valid_from
            FROM fg_memories m
            JOIN fg_types t ON t.id = m.type_id
            JOIN fg_projects p ON p.id = m.project_id AND p.slug = %s
            WHERE t.surfacing_policy = 'always' AND {IN_FORCE}
              AND m.niche_id IS NULL AND m.expired_at IS NULL AND m.tier = 'active'
            ORDER BY t.priority DESC, m.salience DESC, m.valid_from DESC, m.id
            """,
            (global_slug,),
        )

    def proposed_rules(self, project_id: str, niche_ids: list[str],
                       type_slug: str | None) -> list[int]:
        rows = self._all(
            f"""
            SELECT m.item_no FROM fg_memories m JOIN fg_types t ON t.id = m.type_id
            WHERE m.project_id = %(project_id)s AND t.surfacing_policy = 'always'
              AND m.status = 'proposed' AND m.expired_at IS NULL AND m.tier = 'active'
              {_surfacing_niche_clause(niche_ids)}
              {"AND t.slug = %(type_slug)s" if type_slug else ""}
            ORDER BY m.item_no
            """,
            {"project_id": project_id, "niche_ids": niche_ids, "type_slug": type_slug},
        )
        return [r["item_no"] for r in rows]

    def item_counts(self, project_id: str, open_statuses: list[str],
                    stale_statuses: list[str], stale_before: datetime) -> Row:
        return self._one(
            """
            SELECT count(*) AS open,
                   count(*) FILTER (WHERE m.status = ANY(%(stale)s) AND greatest(
                       m.recorded_at, coalesce(m.last_touched_at, m.recorded_at))
                       < %(before)s) AS stale
            FROM fg_memories m JOIN fg_types t ON t.id = m.type_id
            WHERE m.project_id = %(project_id)s AND t.kind = 'item'
              AND t.archived_at IS NULL AND m.expired_at IS NULL AND m.tier = 'active'
              AND m.status = ANY(%(open)s)
            """,
            {"project_id": project_id, "open": open_statuses, "stale": stale_statuses,
             "before": stale_before},
        )

    def references(self, project_id: str, niche_ids: list[str], type_slug: str | None,
                   limit: int) -> list[Row]:
        return self._all(
            f"""
            SELECT m.id::text AS id, m.item_no, t.slug AS type, m.content, n.slug AS niche,
                   {PROVENANCE}
            FROM fg_memories m
            JOIN fg_types t ON t.id = m.type_id
            LEFT JOIN fg_niches n ON n.id = m.niche_id
            WHERE m.project_id = %(project_id)s
              AND t.surfacing_policy = 'reference'
              AND m.expired_at IS NULL AND m.tier = 'active'
              {_surfacing_niche_clause(niche_ids)}
              {"AND t.slug = %(type_slug)s" if type_slug else ""}
            ORDER BY t.priority DESC, m.salience DESC, m.valid_from DESC, m.id
            LIMIT %(limit)s
            """,
            {"project_id": project_id, "niche_ids": niche_ids, "type_slug": type_slug,
             "limit": limit},
        )

    def digests(self, project_id: str, type_limits: list[tuple[str, int]],
                niche_ids: list[str]) -> dict[str, tuple[list[Row], int]]:
        if not type_limits:
            return {}
        deduped = {tid: max(0, int(n)) for tid, n in type_limits}
        type_ids = list(deduped)
        limits = list(deduped.values())
        rows = self._all(
            f"""
            WITH lim AS (
                SELECT type_id, max_n
                FROM UNNEST(%(type_ids)s::uuid[], %(limits)s::int[]) AS l(type_id, max_n)
            ),
            ranked AS (
                SELECT m.type_id::text AS _tid, m.id::text AS id, m.item_no, m.content,
                       n.slug AS niche, {PROVENANCE},
                       row_number() OVER (PARTITION BY m.type_id ORDER BY m.recorded_at DESC, m.id) AS _rn,
                       count(*) OVER (PARTITION BY m.type_id) AS total,
                       l.max_n AS _max_n
                FROM fg_memories m
                JOIN lim l ON l.type_id = m.type_id
                LEFT JOIN fg_niches n ON n.id = m.niche_id
                WHERE m.project_id = %(project_id)s
                  AND m.expired_at IS NULL AND m.tier = 'active'
                  {_surfacing_niche_clause(niche_ids)}
            )
            SELECT * FROM ranked WHERE _rn <= _max_n ORDER BY _tid, _rn
            """,
            {"project_id": project_id, "type_ids": type_ids, "limits": limits,
             "niche_ids": niche_ids},
        )
        out: dict[str, tuple[list[Row], int]] = {}
        for r in rows:
            tid = r.pop("_tid")
            r.pop("_rn", None)
            r.pop("_max_n", None)
            total = int(r["total"])
            bucket = out.setdefault(tid, ([], total))
            bucket[0].append(r)
        return out

    def hydrate(self, memory_ids: list[str]) -> dict[str, Row]:
        if not memory_ids:
            return {}
        rows = self._all(f"SELECT {_ITEM_SELECT} FROM {_ITEM_FROM} WHERE m.id = ANY(%s)",
                         (memory_ids,))
        return {r["id"]: r for r in rows}

    def text_search(self, project_id: str, niche_ids: list[str] | None, type_ids: list[str],
                    query: str, limit: int, *, include_superseded: bool = False,
                    statuses: list[str] | None = None) -> list[ScoredId]:
        return self._backend.search(self.cur, project_id=project_id, niche_ids=niche_ids,
                                    type_ids=type_ids, query=query, limit=limit,
                                    include_superseded=include_superseded, statuses=statuses)

    def child_niche_pins(self, project_id: str, niche_path: str | None, limit: int) -> list[Row]:
        return self._all(
            f"""
            SELECT n.slug, count(m.id) AS pins
            FROM fg_memories m
            JOIN fg_types t ON t.id = m.type_id AND t.surfacing_policy = 'always'
            JOIN fg_niches n ON n.id = m.niche_id
            WHERE m.project_id = %(p)s AND m.expired_at IS NULL AND m.tier = 'active'
              AND {IN_FORCE} AND {child_of(niche_path, '%(p)s', '%(parent)s')}
            GROUP BY n.slug HAVING count(m.id) > 0
            ORDER BY pins DESC, n.slug COLLATE "C" LIMIT %(limit)s
            """,
            {"p": project_id, "parent": niche_path, "limit": limit},
        )

    # ---- whole projects (export/import) -----------------------------------------
    def all_projects(self) -> list[Row]:
        return self._all('SELECT * FROM fg_projects ORDER BY slug COLLATE "C"')

    def niche_rows(self, project_id: str) -> list[Row]:
        return self._all(f"SELECT {', '.join(NICHE_COLUMNS)} FROM fg_niches "
                         'WHERE project_id = %s ORDER BY slug COLLATE "C"', (project_id,))

    def version_rows(self, project_id: str) -> list[Row]:
        return self._all(f"SELECT {', '.join(VERSION_COLUMNS)} FROM fg_memories "
                         "WHERE project_id = %s ORDER BY item_no, recorded_at, id", (project_id,))

    def link_rows(self, project_id: str) -> list[Row]:
        return self._all(f"SELECT {', '.join(LINK_COLUMNS)} FROM fg_links WHERE project_id = %s "
                         "ORDER BY from_item, to_item, kind", (project_id,))

    def holds_memories(self, project_id: str) -> bool:
        return self._one(
            "SELECT EXISTS (SELECT 1 FROM fg_memories WHERE project_id = %(p)s) "
            "OR EXISTS (SELECT 1 FROM fg_links WHERE project_id = %(p)s) AS held",
            {"p": project_id})["held"]

    def applied_data_steps(self) -> list[str]:
        return [r["id"] for r in self._all(
            "SELECT id FROM fg_deploy_migrations WHERE status = 'applied' ORDER BY id")]

    def ids_in_use(self, ids: list[str]) -> dict[str, str]:
        if not ids:
            return {}
        rows = self._all(
            """
            SELECT id::text AS id, 'project' AS kind FROM fg_projects WHERE id = ANY(%(ids)s::uuid[])
            UNION ALL
            SELECT id::text, 'niche' FROM fg_niches WHERE id = ANY(%(ids)s::uuid[])
            UNION ALL
            SELECT id::text, 'type' FROM fg_types WHERE id = ANY(%(ids)s::uuid[])
            UNION ALL
            SELECT id::text, 'version' FROM fg_memories WHERE id = ANY(%(ids)s::uuid[])
            """, {"ids": ids})
        return {r["id"]: r["kind"] for r in rows}


def _restore_value(column: str, value: Any) -> Any:
    # JSON columns as the write path adapts them (None stays SQL NULL for the nullable
    # content_schema); subject_keys is a text[] and takes the list as it is.
    if column in ("metadata", "fields", "old_paths") or (column == "content_schema" and value is not None):
        return Json(value)
    return value


class PgWrite(PgRead, AreaWrites):
    """One atomic Postgres transaction."""

    to_change = " FOR UPDATE OF t"
    to_refer = " FOR KEY SHARE OF t"
    if_free = " FOR NO KEY UPDATE OF t SKIP LOCKED"

    def tell(self, sql: str, values: dict[str, Any]) -> int:
        self.cur.execute(self._said(sql), values)
        return self.cur.rowcount

    def one_at_a_time(self, what: int, where: str) -> None:
        self.cur.execute("SELECT pg_advisory_xact_lock(%s, hashtext(%s))", (what, where))

    def lock_live(self, memory_id: str) -> Row | None:
        return self._one(
            "SELECT * FROM fg_memories WHERE id = %s AND expired_at IS NULL FOR UPDATE",
            (memory_id,),
        )

    def lock_item_head(self, project_id: str, item_no: int) -> Row | None:
        return self._one(
            "SELECT * FROM fg_memories WHERE project_id = %s AND item_no = %s "
            "AND expired_at IS NULL FOR UPDATE", (project_id, item_no))

    def item_version_ids(self, project_id: str, item_no: int) -> list[str]:
        return [r["id"] for r in self._all(
            "SELECT id::text AS id FROM fg_memories WHERE project_id = %s AND item_no = %s "
            "ORDER BY recorded_at, id", (project_id, item_no))]

    def add_link(self, project_id: str, from_item: int, to_item: int, kind: str,
                 created_by: str | None) -> None:
        self.cur.execute(
            "INSERT INTO fg_links (project_id, from_item, to_item, kind, created_by) "
            "VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
            (project_id, from_item, to_item, kind, created_by))

    def repoint_merges(self, project_id: str, old_target: int, new_target: int) -> None:
        self.cur.execute(
            """
            INSERT INTO fg_links (project_id, from_item, to_item, kind, created_by, created_at)
            SELECT project_id, from_item, %(new)s, kind, created_by, created_at FROM fg_links
            WHERE project_id = %(p)s AND to_item = %(old)s AND kind = 'merged_into'
              AND from_item <> %(new)s
            ON CONFLICT DO NOTHING
            """, {"p": project_id, "old": old_target, "new": new_target})
        self.cur.execute(
            "DELETE FROM fg_links WHERE project_id = %s AND to_item = %s AND kind = 'merged_into'",
            (project_id, old_target))

    def drop_links(self, project_id: str, item_nos: list[int]) -> None:
        self.cur.execute("DELETE FROM fg_links WHERE project_id = %(p)s "
                         "AND (from_item = ANY(%(n)s) OR to_item = ANY(%(n)s))",
                         {"p": project_id, "n": item_nos})

    def unlink(self, project_id: str, from_item: int, kind: str) -> None:
        self.cur.execute("DELETE FROM fg_links WHERE project_id = %s AND from_item = %s "
                         "AND kind = %s", (project_id, from_item, kind))

    # Insert-if-absent, then read: an upsert that UPDATEs the existing row would lock the
    # project for the whole write, and the item-number trigger locks it again later, so
    # two writers could take the project and a memory row in opposite orders.
    def insert_project(self, slug: str, title: str | None, description: str | None,
                       metadata: dict[str, Any]) -> Row | None:
        # Whose it is comes from the transaction (the columns' defaults).
        return self._one(
            "INSERT INTO fg_projects (slug, title, description, metadata) "
            "VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING *",
            (slug, title, description, Json(metadata)),
        )

    def ensure_niche(self, project_id: str, slug: str, parent_id: str | None) -> Row:
        return self._one(
            "INSERT INTO fg_niches (project_id, slug, parent_id) VALUES (%s, %s, %s) "
            "ON CONFLICT (project_id, slug) DO NOTHING RETURNING *",
            (project_id, slug, parent_id),
        ) or self._one("SELECT * FROM fg_niches WHERE project_id = %s AND slug = %s",
                       (project_id, slug))

    def insert_type(self, project_id: str, slug: str, *, kind: str, title: str | None,
                    description: str | None, surfacing_policy: str, merge_mode: str, subject_keys: list[str],
                    priority: int, digest_n: int, char_limit: int | None,
                    content_schema: dict[str, Any] | None) -> Row:
        return self._one(
            """
            INSERT INTO fg_types
                (project_id, slug, kind, title, description, surfacing_policy, merge_mode,
                 subject_keys, priority, digest_n, char_limit, content_schema)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (project_id, slug) DO UPDATE SET updated_at = now()
            RETURNING *
            """,
            (project_id, slug, kind, title, description, surfacing_policy, merge_mode,
             subject_keys, priority, digest_n, char_limit,
             json.dumps(content_schema) if content_schema is not None else None),
        )

    def _insert(self, fields: dict[str, Any], *, supersedes_id: str | None = None) -> Row:
        # item_no is filled by the fg_memories_number trigger: a row inserted with its
        # predecessor continues that item, anything else draws the project's next number.
        columns = (*WRITTEN_COLUMNS, "supersedes_id")
        values = [Json(fields[c]) if c in _JSON_COLUMNS else fields[c]
                  for c in WRITTEN_COLUMNS] + [supersedes_id]
        return self._one(
            f"INSERT INTO fg_memories ({', '.join(columns)}) "
            f"VALUES ({', '.join(['%s'] * len(columns))}) "
            "RETURNING id::text AS id, valid_from, item_no",
            values,
        )

    def insert_memory(self, **fields: Any) -> Row:
        new = self._insert(fields)
        self._backend.on_write(self.cur, new["id"], fields["content"])
        return new

    def supersede(self, old_id: str, **fields: Any) -> Row:
        # Expire the old live row FIRST so the live-uniqueness indexes admit the new one.
        self.cur.execute("SELECT id FROM fg_memories WHERE id = %s FOR UPDATE", (old_id,))
        self.cur.execute(
            "UPDATE fg_memories SET expired_at = now(), updated_at = now() WHERE id = %s",
            (old_id,),
        )
        new = self._insert(fields, supersedes_id=old_id)
        self.cur.execute(
            "UPDATE fg_memories SET valid_to = %s, superseded_by_id = %s WHERE id = %s",
            (new["valid_from"], new["id"], old_id),
        )
        self._backend.on_write(self.cur, new["id"], fields["content"])
        return new

    def bump_salience(self, memory_id: str) -> None:
        self.cur.execute(
            "UPDATE fg_memories SET salience = salience + 0.1, last_touched_at = now(), "
            "updated_at = now() WHERE id = %s",
            (memory_id,),
        )

    def soft_forget(self, memory_id: str) -> str | None:
        row = self._one(
            "UPDATE fg_memories SET expired_at = now(), valid_to = now(), updated_at = now() "
            "WHERE id = %s AND expired_at IS NULL RETURNING id::text AS id",
            (memory_id,),
        )
        return row["id"] if row else None

    def memory_ref(self, memory_id: str) -> Row | None:
        return self._one(
            "SELECT id::text AS id, project_id::text AS project_id, type_id::text AS type_id "
            "FROM fg_memories WHERE id = %s",
            (memory_id,),
        )

    def delete_memory(self, memory_id: str) -> None:
        self.cur.execute("DELETE FROM fg_memories WHERE id = %s", (memory_id,))

    def audit(self, memory_id: str, action: str, actor: str | None, detail: dict) -> None:
        self.cur.execute(
            "INSERT INTO fg_audit_log (memory_id, action, actor, detail) VALUES (%s, %s, %s, %s)",
            (memory_id, action, actor, Json(detail)),
        )

    def archive_expired(self, older_than_days: int) -> int:
        total = 0
        while True:
            self.cur.execute(
                """
                WITH batch AS (
                    SELECT id FROM fg_memories
                    WHERE expired_at IS NOT NULL
                      AND expired_at < now() - make_interval(days => %s)
                      AND tier <> 'archive'
                    ORDER BY id
                    LIMIT 5000
                    FOR UPDATE SKIP LOCKED
                )
                UPDATE fg_memories m
                SET tier = 'archive', updated_at = now()
                FROM batch b
                WHERE m.id = b.id
                """,
                (older_than_days,),
            )
            moved = int(self.cur.rowcount or 0)
            total += moved
            if moved < 5000:
                return total

    # ---- restoring an export ------------------------------------------------------
    def lock_project(self, slug: str) -> Row | None:
        # FOR UPDATE conflicts with the key-share lock every insert referencing the
        # project takes, and every new item draws the project's counter: nothing can be
        # added to it until the import commits.
        return self._one("SELECT * FROM fg_projects WHERE slug = %s FOR UPDATE", (slug,))

    def _restore(self, table: str, columns: tuple[str, ...], row: Row) -> None:
        self.cur.execute(
            f"INSERT INTO {table} ({', '.join(columns)}) "
            f"VALUES ({', '.join(['%s'] * len(columns))})",
            [_restore_value(c, row[c]) for c in columns])

    def drop_empty_project(self, project_id: str) -> None:
        # its niches and types go with it (ON DELETE CASCADE); it holds no versions or links
        self.cur.execute("DELETE FROM fg_projects WHERE id = %s", (project_id,))

    def restore_project(self, row: Row) -> None:
        self._restore("fg_projects", PROJECT_COLUMNS, row)

    def restore_niche(self, row: Row) -> None:
        self._restore("fg_niches", (*NICHE_COLUMNS, "parent_id"), row)

    def restore_type(self, row: Row) -> None:
        self._restore("fg_types", TYPE_COLUMNS, row)

    def restore_versions(self, versions: list[tuple[Row, bytes]]) -> None:
        # A given item number stays as it is; superseded_by_id waits until the
        # successor exists (set_successors), since it references a later row.
        # executemany pipelines the statements: one round trip per batch, not per row.
        if not versions:
            return
        columns = [c for c in VERSION_COLUMNS if c != "superseded_by_id"]
        self.cur.executemany(
            f"INSERT INTO fg_memories ({', '.join(columns)}, dedup_hash) "
            f"VALUES ({', '.join(['%s'] * (len(columns) + 1))})",
            [[_restore_value(c, row[c]) for c in columns] + [dedup_hash]
             for row, dedup_hash in versions])
        for row, _ in versions:
            self._backend.on_write(self.cur, row["id"], row["content"])

    def set_successors(self, pairs: list[tuple[str, str]]) -> None:
        if pairs:
            self.cur.executemany("UPDATE fg_memories SET superseded_by_id = %s WHERE id = %s",
                                 [(successor, memory) for memory, successor in pairs])

    def restore_links(self, project_id: str, links: list[Row]) -> None:
        if links:
            self.cur.executemany(
                "INSERT INTO fg_links (project_id, from_item, to_item, kind, created_by, "
                "created_at) VALUES (%s, %s, %s, %s, %s, %s)",
                [(project_id, r["from_item"], r["to_item"], r["kind"], r["created_by"],
                  r["created_at"]) for r in links])


def text_locale_warning() -> str | None:
    """A warning when the database's character locale breaks trigram parity, else None.

    The core scores similarity in Python with Unicode word rules; Postgres only
    prefilters with pg_trgm. Under a C/POSIX character type pg_trgm treats every non-ASCII
    character as a word break, so the prefilter can drop a genuine non-English
    near-duplicate before Python ever scores it.
    """
    # pg_database.datctype, not `SHOW lc_ctype`: that setting no longer exists in PG 17+.
    with cursor() as cur:
        cur.execute("SELECT datctype FROM pg_database WHERE datname = current_database()")
        ctype = cur.fetchone()["datctype"]
    if ctype.upper() in ("C", "POSIX"):
        return (f"database ctype is {ctype!r}: trigram matching ignores non-ASCII text, so "
                "non-English near-duplicates can be missed. Use a UTF-8 locale database.")
    return None


class PostgresStore:
    dialect = "postgres"

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._backend: RelevanceBackend | None = None

    @property
    def backend(self) -> RelevanceBackend:
        if self._backend is None:
            self._backend = get_backend(self._settings)
        return self._backend

    @contextlib.contextmanager
    def read(self) -> Iterator[PgRead]:
        # Autocommit: each statement commits on its own, so a read never idles in a
        # transaction on the shared server.
        with cursor() as cur:
            yield PgRead(cur, self.backend)

    @contextlib.contextmanager
    def snapshot(self) -> Iterator[PgRead]:
        with db_snapshot() as cur:
            yield PgRead(cur, self.backend)

    @contextlib.contextmanager
    def write(self) -> Iterator[PgWrite]:
        with tx() as cur:
            yield PgWrite(cur, self.backend)

    @contextlib.contextmanager
    def write_if_free(self) -> Iterator[PgWrite]:
        # Never waits for the log to reach the disk. Rows somebody holds are left out by
        # whoever writes (``if_free``): here only rows are held, never the store.
        with self.write() as write:
            write.cur.execute("SET LOCAL synchronous_commit = off")
            yield write

    def is_retryable(self, exc: BaseException) -> bool:
        return isinstance(exc, _RETRYABLE)

    def mark_surfaced(self, memory_ids: list[str]) -> None:
        if not memory_ids:
            return
        # SKIP LOCKED: a row a writer holds is simply not stamped this time; the read
        # that triggered this never waits. NO KEY UPDATE doesn't conflict with the key
        # share lock a new version's supersedes_id reference takes, so writers don't
        # wait either. Only last_surfaced_at changes (no trigger watches it), at most
        # daily per row (a staleness signal needs no finer grain).
        with self.write_if_free() as write:
            write.cur.execute(
                """
                UPDATE fg_memories m SET last_surfaced_at = now()
                FROM (SELECT id FROM fg_memories
                      WHERE id = ANY(%s::uuid[])
                        AND (last_surfaced_at IS NULL
                             OR last_surfaced_at < now() - interval '1 day')
                      ORDER BY id FOR NO KEY UPDATE SKIP LOCKED) due
                WHERE m.id = due.id
                """,
                (memory_ids,),
            )
