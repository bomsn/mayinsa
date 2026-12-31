"""A new SQLite file is a new Postgres database as the core sees it, column for column.

The store protocol hides the dialect, but a column missing (or nullable where Postgres
refuses NULL) on one side would only show up as a behaviour difference much later. This
compares the two as they are made: the same tables, the same columns with the same
nullability and type family, the same unique indexes (the write path resolves its races on
them), and the same first project. What each side has on purpose and the other doesn't is
listed here. An extension's tests ask the same of the tables it adds.
"""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Any, NamedTuple

import psycopg
import pytest
from psycopg.rows import dict_row

from mayinsa import migrate, migrate_sqlite
from mayinsa.config import get_settings
from tests.accounts import own_server

pytestmark = pytest.mark.postgres_only  # compares the two; reads Postgres' catalog


@dataclass(frozen=True)
class Apart:
    """What one side has on purpose and the other doesn't."""

    postgres_tables: frozenset[str] = frozenset()
    postgres_columns: frozenset[tuple[str, str]] = frozenset()
    sqlite_tables: frozenset[str] = frozenset()
    sqlite_columns: frozenset[tuple[str, str]] = frozenset()


ENGINE = Apart(
    # what only a server needs: accounts, sign-ins, keys, counts
    postgres_tables=frozenset({
        "fg_users", "fg_oauth_state", "fg_oauth_approvals", "fg_agent_keys", "fg_account_tokens",
        "fg_workspaces", "fg_workspace_members", "fg_tool_calls", "fg_route_times", "fg_faults"}),
    # whose a project is, which account acted, and the columns Postgres ranks with
    postgres_columns=frozenset({
        ("fg_memories", "search_tsv"), ("fg_memories", "body_tsv"), ("fg_memories", "actor_user_id"),
        ("fg_projects", "owner_user_id"), ("fg_projects", "workspace_id")}),
    # Postgres' trigram index is a GIN index; SQLite's is a table the store keeps
    sqlite_tables=frozenset({"fg_memory_trigrams", "fg_trigram_counts"}),
    # what its full-text index is keyed by
    sqlite_columns=frozenset({("fg_memories", "seq")}))

_FAMILY = {
    "uuid": "text", "text": "text", "citext": "text", "USER-DEFINED": "text",
    "timestamp with time zone": "text", "jsonb": "text", "ARRAY": "text",
    "bigint": "integer", "integer": "integer", "real": "real", "bytea": "blob",
    "boolean": "integer",
}


class New(NamedTuple):
    # connections of their own: before every test the service goes back to the store they all share
    database: psycopg.Connection[dict[str, Any]]
    file: sqlite3.Connection


@contextlib.contextmanager
def new_stores(folder: Path, postgres: Sequence[Traversable] = (),
               sqlite: Sequence[Traversable] = ()) -> Iterator[New]:
    """A database and a file, each as its first start leaves it, with the files an extension adds
    to each."""
    with own_server() as url:
        migrate.apply_migrations(include_optional=False, added=postgres)
        path = (folder / "parity.db").as_posix()
        migrate_sqlite.apply(path, get_settings(), sqlite)
        with (psycopg.connect(url, row_factory=dict_row, autocommit=True) as database,
              contextlib.closing(sqlite3.connect(path)) as file):
            file.row_factory = sqlite3.Row
            yield New(database, file)


@pytest.fixture(scope="module")
def new(db, tmp_path_factory) -> Iterator[New]:
    with new_stores(tmp_path_factory.mktemp("parity")) as stores:
        yield stores


Columns = dict[str, dict[str, tuple[str, bool]]]


def columns_on_postgres(database: psycopg.Connection[dict[str, Any]], apart: Apart) -> Columns:
    out: Columns = {}
    for r in database.execute("SELECT table_name, column_name, data_type, is_nullable "
                              "FROM information_schema.columns WHERE table_schema = 'public' "
                              "AND table_name LIKE 'fg%'"):
        table, column = r["table_name"], r["column_name"]
        if table not in apart.postgres_tables and (table, column) not in apart.postgres_columns:
            out.setdefault(table, {})[column] = (_FAMILY[r["data_type"]], r["is_nullable"] == "NO")
    return out


def _tables(file: sqlite3.Connection, apart: Apart) -> list[str]:
    return [r["name"] for r in file.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE 'fg%' "
        "AND name NOT LIKE 'fg_memories_fts%'") if r["name"] not in apart.sqlite_tables]


def columns_on_sqlite(file: sqlite3.Connection, apart: Apart) -> Columns:
    out: Columns = {}
    for table in _tables(file, apart):
        for c in file.execute(f"PRAGMA table_info({table})"):
            if (table, c["name"]) not in apart.sqlite_columns:
                # a primary key column is NOT NULL in Postgres; SQLite reports notnull=0 for it
                out.setdefault(table, {})[c["name"]] = (c["type"].lower(), bool(c["notnull"] or c["pk"]))
    return out


def test_the_same_tables_and_columns(new):
    assert columns_on_sqlite(new.file, ENGINE) == columns_on_postgres(new.database, ENGINE)


Indexes = set[tuple[str, tuple[str, ...], tuple[str, ...]]]

_PARTIAL = ("expired_at IS NULL", "subject IS NOT NULL", "external_id IS NOT NULL")
# A key is unique in each area and once where there is none: an index sees no two NULLs as equal
_NONE_TOO = re.compile(r"coalesce\((\w+), '[^']*'(?:::uuid)?\)", re.IGNORECASE)


def unique_on_postgres(database: psycopg.Connection[dict[str, Any]], apart: Apart) -> Indexes:
    """Each by table, columns and the rows it covers: each engine names a constraint's index
    its own way, so names don't count."""
    found: Indexes = set()
    for r in database.execute(
            "SELECT tablename, indexdef FROM pg_indexes WHERE schemaname = 'public' "
            "AND indexdef LIKE 'CREATE UNIQUE INDEX%%' AND indexname NOT LIKE '%%_pkey' "
            "AND NOT tablename = ANY(%s)", (sorted(apart.postgres_tables),)):
        named = r["indexdef"].split("btree (", 1)[1].split(" WHERE ", 1)[0]
        named = named.split(") NULLS NOT DISTINCT", 1)[0].removesuffix(")")
        # a file is one workspace, so its rows don't say which
        columns = tuple(c for c in _NONE_TOO.sub(r"\1 or none", named).split(", ")
                        if (r["tablename"], c) not in apart.postgres_columns)
        where = r["indexdef"].split(" WHERE ", 1)[1] if " WHERE " in r["indexdef"] else ""
        found.add((r["tablename"], columns, tuple(c for c in _PARTIAL if c in where)))
    return found


def unique_on_sqlite(file: sqlite3.Connection, apart: Apart) -> Indexes:
    found: Indexes = set()
    for table in _tables(file, apart):
        for index in file.execute(f"PRAGMA index_list({table})").fetchall():
            if not index["unique"] or index["origin"] == "pk":
                continue
            row = file.execute("SELECT sql FROM sqlite_master WHERE name = ?", (index["name"],)).fetchone()
            made = (row and row["sql"]) or ""  # a constraint's own index has no statement
            # a column it takes an expression of has no name there: its statement says which
            none_too = iter(_NONE_TOO.findall(made))
            columns = tuple(c["name"] or f"{next(none_too)} or none"
                            for c in file.execute(f"PRAGMA index_info({index['name']})"))
            where = made.split(" WHERE ", 1)[1] if " WHERE " in made else ""
            found.add((table, columns, tuple(c for c in _PARTIAL if c in where)))
    return found


def test_the_same_unique_indexes(new):
    # SQLite's memory id is UNIQUE beside its seq rowid; Postgres' is the primary key
    ours = unique_on_sqlite(new.file, ENGINE) - {("fg_memories", ("id",), ())}
    assert ours == unique_on_postgres(new.database, ENGINE)


def test_both_start_with_the_same_project(new):
    of_project = "SELECT slug, title, description, metadata FROM fg_projects"
    of_type = ("SELECT t.slug, t.kind, t.title, t.description, t.surfacing_policy, t.merge_mode, "
               "t.subject_keys, t.priority, t.digest_n, t.char_limit, t.content_schema "
               "FROM fg_types t JOIN fg_projects p ON p.id = t.project_id WHERE p.slug = 'global' "
               "ORDER BY t.slug")

    def on_sqlite(query: str) -> list[dict]:
        return [{k: json.loads(v) if k in ("metadata", "subject_keys") else v
                 for k, v in dict(r).items()} for r in new.file.execute(query)]

    assert on_sqlite(of_project) == new.database.execute(of_project).fetchall() != []
    assert on_sqlite(of_type) == new.database.execute(of_type).fetchall() != []
