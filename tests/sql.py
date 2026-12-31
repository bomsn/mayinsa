"""Tests' own SQL (setup, ground truth), run on whichever store the test runs against.

A test that runs on both stores writes its SQL once, in Postgres' spelling, and this
runs it as is on Postgres and translated on SQLite. The translation covers only what
the two dialects spell differently but mean the same: parameter markers, casts to
text/uuid/jsonb, ``= ANY(list)``, ``now()``, and ``doc->>'key'`` (the store's
``json_text``, which reads a number as text as Postgres does). Anything else
Postgres-only is refused
with the reason, so a test can't quietly assert something different on SQLite: rewrite
it portably (or in Python), or mark the test ``postgres_only``.
"""

from __future__ import annotations

import contextlib
import re
import sqlite3
from collections.abc import Iterator
from typing import Any

from mayinsa.config import get_settings
from mayinsa.store import sqlite_path

_NOT_PORTABLE = (
    (re.compile(r"\binterval\b", re.I), "interval arithmetic"),
    (re.compile(r"\bmake_interval\b", re.I), "interval arithmetic"),
    (re.compile(r"\bUSING\b"), "DELETE ... USING"),
    (re.compile(r"\bUPDATE\s+\w+\s+\w+\s+SET\b.*\bFROM\b", re.I | re.S), "UPDATE ... FROM"),
    (re.compile(r"\bFOR\s+(NO\s+KEY\s+)?UPDATE\b", re.I), "row locks"),
    (re.compile(r"\bILIKE\b", re.I), "ILIKE"),
    (re.compile(r"\bDISTINCT\s+ON\b", re.I), "DISTINCT ON"),
    (re.compile(r"\binformation_schema\b|\bto_regclass\b|\bpg_\w+", re.I), "a Postgres catalog"),
    (re.compile(r"\bto_jsonb?\b|\bjsonb_\w+", re.I), "a Postgres JSON function"),
    # JSON '->' returns JSON in Postgres but SQL values in SQLite; '->>' is translated
    (re.compile(r"->(?!>)"), "the JSON '->' operator"),
    # case-sensitive in Postgres, case-insensitive in SQLite
    (re.compile(r"\bLIKE\b", re.I), "LIKE"),
)
# Only casts that change nothing a test compares (SQLite stores ids and JSON as text); a
# numeric cast would turn a comparison into a text one there, so it is refused.
_CAST = re.compile(r"::(?:uuid\[\]|(?:text|uuid|jsonb|json)\b)")
_JSON_TEXT = re.compile(r"([\w.]+)\s*->>\s*'(\w+)'")
_ANY = re.compile(r"=\s*ANY\(\s*(\?|:\w+)\s*\)", re.I)
_NAMED = re.compile(r"%\((\w+)\)s")
_NOW = "(strftime('%Y-%m-%dT%H:%M:%f', 'now') || '000Z')"


def dialect() -> str:
    return "sqlite" if sqlite_path(get_settings().database_url) else "postgres"


def translate(sql: str) -> str:
    """Postgres-spelled SQL as SQLite runs it (see the module docstring)."""
    for pattern, what in _NOT_PORTABLE:
        if pattern.search(sql):
            raise AssertionError(f"not portable to SQLite ({what}); rewrite the test's SQL "
                                 f"portably or mark it postgres_only: {sql!r}")
    out = _CAST.sub("", sql)
    if "::" in out:
        raise AssertionError(f"not portable to SQLite (a cast): {sql!r}")
    out = _NAMED.sub(r":\1", out).replace("%s", "?").replace("%%", "%")
    out = _ANY.sub(r"IN (SELECT value FROM json_each(\1))", out)
    out = _JSON_TEXT.sub(r"json_text(\1, '\2')", out)
    return re.sub(r"\bnow\(\)", _NOW, out, flags=re.I)


def _bind(params: Any) -> Any:
    from mayinsa.store.sqlite import _param

    if params is None:
        return ()
    if isinstance(params, dict):
        return {k: _param(_unwrap(v)) for k, v in params.items()}
    return tuple(_param(_unwrap(v)) for v in params)


def _unwrap(value: Any) -> Any:
    return getattr(value, "obj", value) if type(value).__name__ in ("Json", "Jsonb") else value


class _SqliteCursor:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._cur: sqlite3.Cursor | None = None

    def execute(self, sql: str, params: Any = None) -> None:
        self._cur = self._conn.execute(translate(sql), _bind(params))

    def fetchone(self) -> dict | None:
        return self._cur.fetchone()

    def fetchall(self) -> list[dict]:
        return self._cur.fetchall()

    @property
    def rowcount(self) -> int:
        return self._cur.rowcount


def _sqlite() -> sqlite3.Connection:
    from mayinsa.store.sqlite import _connection

    settings = get_settings()
    return _connection(sqlite_path(settings.database_url), settings)


@contextlib.contextmanager
def tx() -> Iterator[Any]:
    """One transaction, committed when the block exits cleanly."""
    if dialect() == "postgres":
        from mayinsa.db import tx as pg_tx

        with pg_tx() as cur:
            yield cur
        return
    conn = _sqlite()
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield _SqliteCursor(conn)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def fetch_all(sql: str, params: Any = None) -> list[dict]:
    if dialect() == "postgres":
        from mayinsa.db import fetch_all as pg_fetch_all

        return pg_fetch_all(sql, params)
    cur = _SqliteCursor(_sqlite())
    cur.execute(sql, params)
    return cur.fetchall()


def fetch_one(sql: str, params: Any = None) -> dict | None:
    if dialect() == "postgres":
        from mayinsa.db import fetch_one as pg_fetch_one

        return pg_fetch_one(sql, params)
    cur = _SqliteCursor(_sqlite())
    cur.execute(sql, params)
    rows = cur.fetchall()  # read to the end: an open statement keeps its snapshot
    return rows[0] if rows else None


class _Session:
    """Another process's connection: ``execute`` within its open transaction,
    ``commit`` to end it (whatever is left is committed when the block exits)."""

    def __init__(self, conn: Any, cur: Any, commit: Any) -> None:
        self.conn, self._cur, self._commit = conn, cur, commit

    def execute(self, sql: str, params: Any = None) -> Any:
        self._cur.execute(sql, params)
        return self._cur

    def commit(self) -> None:
        self._commit()


@contextlib.contextmanager
def separate_transaction() -> Iterator[_Session]:
    """A transaction on a connection of its own, as another process would hold one. On
    SQLite it holds the file's write lock from the start, so every other writer waits
    for it."""
    if dialect() == "postgres":
        import psycopg
        from psycopg.rows import dict_row

        with psycopg.connect(get_settings().database_url, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                yield _Session(conn, cur, conn.commit)
        return
    from mayinsa.store.sqlite import connect

    settings = get_settings()
    conn = connect(sqlite_path(settings.database_url), settings)

    def commit() -> None:
        if conn.in_transaction:
            conn.execute("COMMIT")

    try:
        conn.execute("BEGIN IMMEDIATE")
        yield _Session(conn, _SqliteCursor(conn), commit)
        commit()
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        conn.close()


def unique_violation() -> Exception:
    """The error the active store raises when a concurrent writer took a live key first
    (what the write path retries on)."""
    if dialect() == "postgres":
        from psycopg import errors as pg_errors

        return pg_errors.UniqueViolation("duplicate key value violates unique constraint")
    return sqlite3.IntegrityError("UNIQUE constraint failed: fg_memories.dedup_hash")
