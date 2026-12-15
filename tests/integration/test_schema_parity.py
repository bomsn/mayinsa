"""The SQLite baseline is the Postgres schema the core sees, column for column.

The store protocol hides the dialect, but a column missing (or nullable where Postgres
refuses NULL) on one side would only show up as a behaviour difference much later. This
compares a freshly migrated SQLite file with the Postgres test database: the same core
tables, the same columns with the same nullability and type family, the same unique
live-row indexes (the write path resolves its races on them), and the same seeded
global project. What each side has on purpose and the other doesn't is listed here.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from mayinsa import migrate_sqlite
from mayinsa.config import get_settings
from mayinsa.migrations.post_deploy import m2026_10_10_reasons_in_rule_descriptions as reasons
from tests.sql import fetch_all

pytestmark = pytest.mark.postgres_only  # compares the two; reads Postgres' catalog

# Server-only features (accounts, OAuth, hosted per-agent keys) stay on Postgres.
_POSTGRES_ONLY_TABLES = {
    "fg_users", "fg_oauth_state", "fg_oauth_approvals", "fg_agent_keys", "fg_account_tokens",
}
# Postgres ranks with generated tsvector columns (and the optional pgvector embedding);
# per-tenant project ownership stays Postgres-only; SQLite uses FTS5 keyed by seq.
_POSTGRES_ONLY_COLUMNS = {("fg_memories", "search_tsv"), ("fg_memories", "body_tsv"),
                          ("fg_memories", "embedding"), ("fg_projects", "owner_user_id")}
_SQLITE_ONLY_COLUMNS = {("fg_memories", "seq")}
# Postgres' trigram index is a GIN index; SQLite's is a table the store keeps.
_SQLITE_ONLY_TABLES = {"fg_memory_trigrams", "fg_trigram_counts"}

_FAMILY = {
    "uuid": "text", "text": "text", "citext": "text", "USER-DEFINED": "text",
    "timestamp with time zone": "text", "jsonb": "text", "ARRAY": "text",
    "bigint": "integer", "integer": "integer", "real": "real", "bytea": "blob",
}


@pytest.fixture()
def sqlite_file(tmp_path):
    path = (tmp_path / "parity.db").as_posix()
    migrate_sqlite.apply(path, get_settings())
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    yield conn
    conn.close()


def _pg_columns() -> dict[str, dict[str, tuple[str, bool]]]:
    rows = fetch_all("SELECT table_name, column_name, data_type, is_nullable "
                     "FROM information_schema.columns WHERE table_schema = 'public' "
                     "AND table_name LIKE 'fg%%'")
    out: dict[str, dict[str, tuple[str, bool]]] = {}
    for r in rows:
        if r["table_name"] in _POSTGRES_ONLY_TABLES:
            continue
        if (r["table_name"], r["column_name"]) in _POSTGRES_ONLY_COLUMNS:
            continue
        out.setdefault(r["table_name"], {})[r["column_name"]] = (
            _FAMILY[r["data_type"]], r["is_nullable"] == "NO")
    return out


def _sqlite_columns(conn: sqlite3.Connection) -> dict[str, dict[str, tuple[str, bool]]]:
    tables = [r["name"] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE 'fg%' "
        "AND name NOT LIKE 'fg_memories_fts%' AND name <> 'sqlite_sequence'")]
    out: dict[str, dict[str, tuple[str, bool]]] = {}
    for table in tables:
        if table in _SQLITE_ONLY_TABLES:
            continue
        for c in conn.execute(f"PRAGMA table_info({table})"):
            if (table, c["name"]) in _SQLITE_ONLY_COLUMNS:
                continue
            # a primary key column is NOT NULL in Postgres; SQLite reports notnull=0 for it
            out.setdefault(table, {})[c["name"]] = (c["type"].lower(),
                                                     bool(c["notnull"] or c["pk"]))
    return out


def test_the_same_core_tables_and_columns(db, sqlite_file):
    pg, lite = _pg_columns(), _sqlite_columns(sqlite_file)
    assert sorted(pg) == sorted(lite)
    for table in pg:
        assert pg[table] == lite[table], table


_PARTIAL = ("expired_at IS NULL", "subject IS NOT NULL", "external_id IS NOT NULL")


def test_the_same_unique_indexes(db, sqlite_file):
    """Each unique index (the live-row ones the write path resolves races on, and the
    slug constraints), compared by table, columns and the rows it covers: each engine
    names a constraint's index its own way, so names don't count."""
    pg = set()
    for r in fetch_all("SELECT tablename, indexdef FROM pg_indexes WHERE schemaname = 'public' "
                       "AND indexdef LIKE 'CREATE UNIQUE INDEX%%' AND indexname NOT LIKE '%%_pkey' "
                       "AND tablename NOT IN ('fg_users', 'fg_oauth_state', 'fg_oauth_approvals', 'fg_agent_keys', 'fg_account_tokens')"):
        cols = tuple(r["indexdef"].split("btree (", 1)[1].split(")", 1)[0].split(", "))
        if r["tablename"] == "fg_projects" and cols == ("owner_user_id", "slug"):
            cols = ("slug",)
        where = r["indexdef"].split(" WHERE ", 1)[1] if " WHERE " in r["indexdef"] else ""
        pg.add((r["tablename"], cols, tuple(c for c in _PARTIAL if c in where)))
    lite = set()
    tables = [r["name"] for r in sqlite_file.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE 'fg%' "
        "AND name NOT LIKE 'fg_memories_fts%'")]
    for table in tables:
        if table in _SQLITE_ONLY_TABLES:
            continue
        for ix in sqlite_file.execute(f"PRAGMA index_list({table})"):
            if not ix["unique"] or ix["origin"] == "pk":
                continue
            cols = tuple(c["name"] for c in sqlite_file.execute(f"PRAGMA index_info({ix['name']})"))
            sql = sqlite_file.execute("SELECT sql FROM sqlite_master WHERE name = ?",
                                      (ix["name"],)).fetchone()
            where = (sql["sql"] or "").split(" WHERE ", 1)[1] if sql and sql["sql"] and \
                " WHERE " in sql["sql"] else ""
            lite.add((table, cols, tuple(c for c in _PARTIAL if c in where)))
    # SQLite's memory id is UNIQUE beside its seq rowid; Postgres' is the primary key
    lite.discard(("fg_memories", ("id",), ()))
    assert pg == lite


def test_the_global_project_starts_the_same(db, sqlite_file):
    """Postgres seeds global in 0006 and its data step rewrites the preference text; the
    SQLite baseline seeds today's text directly."""
    columns = ("slug", "kind", "title", "description", "surfacing_policy", "merge_mode",
               "subject_keys", "priority", "digest_n", "char_limit", "content_schema")
    rewritten = {(slug, kind, old): new for slug, kind, old, new in reasons._REWRITES}
    pg = {}
    for r in fetch_all(f"SELECT {', '.join('t.' + c for c in columns)} FROM fg_types t "
                       "JOIN fg_projects p ON p.id = t.project_id WHERE p.slug = 'global' "
                       "AND t.slug IN ('preference', 'pattern', 'note')"):
        r["description"] = rewritten.get((r["slug"], r["kind"], r["description"]),
                                         r["description"])
        pg[r["slug"]] = r
    lite = {}
    for r in sqlite_file.execute(
            f"SELECT {', '.join('t.' + c for c in columns)} FROM fg_types t "
            "JOIN fg_projects p ON p.id = t.project_id WHERE p.slug = 'global'"):
        row = dict(r)
        row["subject_keys"] = json.loads(row["subject_keys"])
        lite[row["slug"]] = row
    assert pg == lite
    project = ("title", "description", "metadata")
    pg_global = fetch_all(f"SELECT {', '.join(project)} FROM fg_projects WHERE slug = 'global'")
    lite_global = [dict(r) for r in sqlite_file.execute(
        f"SELECT {', '.join(project)} FROM fg_projects WHERE slug = 'global'")]
    lite_global[0]["metadata"] = json.loads(lite_global[0]["metadata"])
    assert pg_global == lite_global
