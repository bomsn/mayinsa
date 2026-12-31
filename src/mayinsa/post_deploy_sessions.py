"""What differs between the stores when a data step runs (post_deploy.py): how its transaction
starts and ends, and how a ledger row is written."""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING

from .migrations.post_deploy import MigrationContext, SqliteMigrationContext

if TYPE_CHECKING:  # a SQLite store's run never needs the postgres extra
    import psycopg

LEDGER = "fg_deploy_migrations"

# A DDL statement queued behind a long reader stalls every later query on that table,
# i.e. the live product. Past this wait the statement fails, the migration rolls back
# and is recorded failed, and the next deploy retries it.
MIGRATION_LOCK_TIMEOUT = "5s"
# Backfills are deploy-time work and may legitimately outlast the request-path timeout.
MIGRATION_STATEMENT_TIMEOUT = "10min"


class PostgresSession:
    dialect = "postgres"

    def __init__(self, conn: psycopg.Connection) -> None:
        self.conn = conn

    def begin(self) -> None:  # psycopg opens a transaction with the first statement
        return None

    def commit(self) -> None:
        self.conn.commit()

    def rollback(self) -> None:
        self.conn.rollback()

    def bound(self, ctx: MigrationContext) -> None:
        ctx.execute(f"SET LOCAL lock_timeout = '{MIGRATION_LOCK_TIMEOUT}'")
        ctx.execute(f"SET LOCAL statement_timeout = '{MIGRATION_STATEMENT_TIMEOUT}'")

    def record(self, migration_id: str, status: str, detail: str, duration_ms: int,
               release_sha: str | None) -> None:
        with self.conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO {LEDGER} (id, status, applied_at, release_sha, duration_ms, "
                "detail) VALUES (%s, %s, now(), %s, %s, %s) "
                "ON CONFLICT (id) DO UPDATE SET status = EXCLUDED.status, "
                "applied_at = EXCLUDED.applied_at, release_sha = EXCLUDED.release_sha, "
                "duration_ms = EXCLUDED.duration_ms, detail = EXCLUDED.detail",
                (migration_id, status, release_sha, duration_ms, detail[:2000]),
            )


class SqliteSession:
    """One write transaction per step, as on Postgres: a step that fails (or that SQLite
    rolls back whole, on a full disk or an I/O error) takes only its own work with it,
    earlier steps stay applied, and the live server's writes interleave between steps."""

    dialect = "sqlite"

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def begin(self) -> None:
        self.conn.execute("BEGIN IMMEDIATE")

    def commit(self) -> None:
        if self.conn.in_transaction:
            self.conn.execute("COMMIT")

    def rollback(self) -> None:
        if self.conn.in_transaction:
            self.conn.execute("ROLLBACK")

    def bound(self, ctx: SqliteMigrationContext) -> None:
        return None  # one writer at a time; the connection's busy timeout bounds waits

    def record(self, migration_id: str, status: str, detail: str, duration_ms: int,
               release_sha: str | None) -> None:
        from .store.sqlite import to_text, utcnow

        self.conn.execute(
            f"INSERT INTO {LEDGER} (id, status, applied_at, release_sha, duration_ms, "
            "detail) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (id) DO UPDATE SET status = excluded.status, "
            "applied_at = excluded.applied_at, release_sha = excluded.release_sha, "
            "duration_ms = excluded.duration_ms, detail = excluded.detail",
            (migration_id, status, to_text(utcnow()), release_sha, duration_ms,
             detail[:2000]),
        )
