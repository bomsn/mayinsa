"""Post-deploy migrations (stage 2 of 2): settle the data steps a release owes.

``deploy.sh`` runs this once the new app passes its health check, so the backfills and
contract steps a release needs are performed by the release, not remembered by a
person. The module contract lives in ``migrations/post_deploy/__init__.py``.

Guarantees:

- **It never breaks a deploy.** The new code is already serving when this runs, so
  there is nothing to roll back to. A failure is recorded, reported, and retried on the
  next deploy; the exit code is for a human or an alert, not for the deploy script.
- **It never half-applies a migration.** Each one runs in a single transaction with its
  own ``verify``, and the ledger row is written in that same transaction. A rejected
  outcome rolls back completely, including its ledger row.
- **Two runs cannot race.** A Postgres advisory lock is held for the whole run; a second
  runner that can't take it reports that and exits instead of applying twice. On a
  SQLite store an OS lock on a file beside the database does the same (released when
  the run or its process ends), and each migration takes the write lock for its own
  transaction only, so the live server keeps writing between them.
- **A step that must wait, waits.** ``precondition`` can defer with a reason. The
  deferral is recorded (so "what is this release still waiting on" has an answer once
  the log scrolls away) and reconsidered on the next run.
- **A step that can't run on this store says so.** A migration that doesn't declare the
  store's dialect is recorded failed with that reason on it, never skipped in silence.

Usage::

    mayinsa-migrate --post-deploy --dry-run          # what would run, touching nothing
    mayinsa-migrate --post-deploy --release-sha SHA  # settle them (what deploy.sh calls)
    mayinsa-migrate --post-deploy --json             # machine-readable report

Exit code 0 when every migration is applied, already applied, or deferred; 1 when any
failed or the run could not start (no lock, no database, no ledger).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import sqlite3
import sys
import time
from collections.abc import Iterator
from types import ModuleType
from typing import TYPE_CHECKING, Any, Iterable

from . import extras, names, oslock
from .config import Settings, get_settings
from .migrations.post_deploy import (
    Defer,
    MigrationContext,
    SqliteMigrationContext,
    dialects,
    discover,
)

if TYPE_CHECKING:  # a SQLite store's run never needs the postgres extra
    import psycopg

APPLIED = "applied"
DEFERRED = "deferred"
FAILED = "failed"
ALREADY = "already applied"
WOULD_RUN = "would run"

_LEDGER = "fg_deploy_migrations"

# Fixed, distinct from the schema runner's key: the two stages never share a lock, so a
# container booting (schema stage) can't wedge behind a long backfill or vice versa.
# Session-scoped, so Postgres releases it if the process dies mid-run.
_ADVISORY_LOCK_KEY = 8237652

# A DDL statement queued behind a long reader stalls every later query on that table,
# i.e. the live product. Past this wait the statement fails, the migration rolls back
# and is recorded failed, and the next deploy retries it.
MIGRATION_LOCK_TIMEOUT = "5s"
# Backfills are deploy-time work and may legitimately outlast the request-path timeout.
MIGRATION_STATEMENT_TIMEOUT = "10min"

_BUSY = "another run is already settling post-deploy migrations"

logger = logging.getLogger(__name__)


class LedgerMissing(RuntimeError):
    """The ledger table is absent, so nothing can be recorded or skipped."""


def _ledger_missing() -> LedgerMissing:
    return LedgerMissing(
        f"{_LEDGER} does not exist. Run the schema stage first "
        f"(`{names.APP}-migrate`); without the ledger every migration would repeat.")


# --------------------------------------------------------------------------- stores
# What differs between the stores: how a step's transaction starts and ends, and how a
# ledger row is written. _run_one is the same for both.


class _PostgresSession:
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
                f"INSERT INTO {_LEDGER} (id, status, applied_at, release_sha, duration_ms, "
                "detail) VALUES (%s, %s, now(), %s, %s, %s) "
                "ON CONFLICT (id) DO UPDATE SET status = EXCLUDED.status, "
                "applied_at = EXCLUDED.applied_at, release_sha = EXCLUDED.release_sha, "
                "duration_ms = EXCLUDED.duration_ms, detail = EXCLUDED.detail",
                (migration_id, status, release_sha, duration_ms, detail[:2000]),
            )


class _SqliteSession:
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
            f"INSERT INTO {_LEDGER} (id, status, applied_at, release_sha, duration_ms, "
            "detail) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (id) DO UPDATE SET status = excluded.status, "
            "applied_at = excluded.applied_at, release_sha = excluded.release_sha, "
            "duration_ms = excluded.duration_ms, detail = excluded.detail",
            (migration_id, status, to_text(utcnow()), release_sha, duration_ms,
             detail[:2000]),
        )


# --------------------------------------------------------------------------- one step


def _row(module: ModuleType, status: str, detail: str = "", awaiting_person: bool = False) -> dict:
    return {"id": module.ID, "title": module.TITLE, "status": status, "detail": detail,
            "awaiting_person": awaiting_person}


def _run_one(session: Any, module: ModuleType, ctx: Any, release_sha: str | None) -> dict:
    """One migration, one transaction. Never raises."""
    started = time.monotonic()
    if session.dialect not in dialects(module):
        return _record_failure(session, module, (
            f"does not run on a {session.dialect} store (DIALECTS = {dialects(module)}); "
            "a release must ship it for every store"), started, release_sha)
    try:
        session.begin()  # on SQLite, the write lock: a live writer may hold it past the wait
    except Exception as exc:  # noqa: BLE001 - recorded, never propagated
        return _record_failure(session, module, f"could not start: {exc}", started,
                               release_sha)
    try:
        deferral = module.precondition(ctx)
    except Exception as exc:  # noqa: BLE001 - recorded, never propagated
        session.rollback()
        return _record_failure(session, module, f"precondition raised: {exc}", started,
                               release_sha)
    if deferral:
        reason = deferral.reason if isinstance(deferral, Defer) else str(deferral)
        awaiting = bool(getattr(deferral, "awaiting_person", False))
        session.rollback()
        try:
            session.begin()
            session.record(module.ID, DEFERRED, reason, 0, release_sha)
            session.commit()
        except Exception:  # noqa: BLE001
            session.rollback()
            logger.error("could not record the deferral of %s", module.ID, exc_info=True)
        return _row(module, DEFERRED, reason, awaiting)

    try:
        session.bound(ctx)
        detail = module.forward(ctx) or ""
        module.verify(ctx)
        elapsed = int((time.monotonic() - started) * 1000)
        session.record(module.ID, APPLIED, detail, elapsed, release_sha)
        session.commit()
        return _row(module, APPLIED, detail)
    except Exception as exc:  # noqa: BLE001 - recorded, never propagated
        session.rollback()
        logger.error("post-deploy migration %s failed", module.ID, exc_info=True)
        return _record_failure(session, module, f"{type(exc).__name__}: {exc}", started,
                               release_sha)


def _record_failure(session: Any, module: ModuleType, detail: str, started: float,
                    release_sha: str | None) -> dict:
    # Written in a fresh transaction: the one that ran the migration is gone, and a
    # record of the failure is worth more than a tidy rollback of the bookkeeping.
    elapsed = int((time.monotonic() - started) * 1000)
    try:
        session.begin()
        session.record(module.ID, FAILED, detail, elapsed, release_sha)
        session.commit()
    except Exception:  # noqa: BLE001
        session.rollback()
        logger.error("could not record the failure of %s", module.ID, exc_info=True)
    return _row(module, FAILED, detail)


def _settle(session: Any, ctx: Any, modules: list[ModuleType], settled: set[str],
            release_sha: str | None, dry_run: bool, results: list[dict]) -> None:
    """Each outcome goes into ``results`` as it happens: a run aborted partway (a lost
    connection) still reports what it settled."""
    for module in modules:
        if module.ID in settled:
            results.append(_row(module, ALREADY))
        elif dry_run:
            results.append(_row(module, WOULD_RUN))
        else:
            results.append(_run_one(session, module, ctx, release_sha))


def _report(results: list[dict]) -> dict[str, Any]:
    failed = [r for r in results if r["status"] == FAILED]
    return {"ok": not failed, "error": None, "results": results}


# --------------------------------------------------------------------------- Postgres


def _connect() -> psycopg.Connection:
    psycopg = extras.need("psycopg", extras.POSTGRES, "a Postgres store")
    from psycopg.rows import dict_row

    conn = psycopg.connect(get_settings().database_url, connect_timeout=10, row_factory=dict_row,
                           prepare_threshold=None)  # see db._new_conn
    try:
        with conn.cursor() as cur:
            cur.execute("SET TIME ZONE 'UTC'")
        conn.commit()
    except BaseException:
        conn.close()
        raise
    return conn


def _settled_ids(conn: psycopg.Connection) -> set[str]:
    """Ids already applied. A failed or deferred row is not settled: it is retried."""
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass(%s) IS NOT NULL AS ok", (f"public.{_LEDGER}",))
        if not cur.fetchone()["ok"]:
            raise _ledger_missing()
        cur.execute(f"SELECT id FROM {_LEDGER} WHERE status = %s", (APPLIED,))
        return {row["id"] for row in cur.fetchall()}


def _run_postgres(modules: list[ModuleType], release_sha: str | None,
                  dry_run: bool) -> dict[str, Any]:
    results: list[dict] = []
    try:
        conn = _connect()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"could not reach the database: {exc}", "results": []}
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s) AS got", (_ADVISORY_LOCK_KEY,))
            got_lock = bool(cur.fetchone()["got"])
        conn.rollback()
        if not got_lock:
            return {"ok": False, "error": _BUSY, "results": []}
        try:
            settled = _settled_ids(conn)
            conn.rollback()
            ctx = MigrationContext(connection=conn, release_sha=release_sha)
            _settle(_PostgresSession(conn), ctx, modules, settled, release_sha, dry_run,
                    results)
        finally:
            # Roll back before unlocking: an aborted transaction would make the unlock
            # itself raise, which is exactly when releasing matters most.
            try:
                conn.rollback()
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_advisory_unlock(%s)", (_ADVISORY_LOCK_KEY,))
                conn.commit()
            except Exception:  # noqa: BLE001
                logger.error("could not release the post-deploy lock; it clears when this "
                             "process exits", exc_info=True)
    except LedgerMissing as exc:
        return {"ok": False, "error": str(exc), "results": results}
    except Exception as exc:  # noqa: BLE001
        logger.error("post-deploy run could not complete", exc_info=True)
        return {"ok": False, "error": f"run aborted: {exc}", "results": results}
    finally:
        conn.close()
    return _report(results)


# --------------------------------------------------------------------------- SQLite


@contextlib.contextmanager
def _run_lock(path: str) -> Iterator[bool]:
    """Whether this run holds the store's post-deploy lock: an OS lock on a file beside
    the database, so (as Postgres' session advisory lock) it is released when the run
    ends or its process dies, and it never blocks the live server's writes."""
    with oslock.exclusive(f"{path}.post-deploy.lock") as held:
        yield held


def _run_sqlite(path: str, settings: Settings, modules: list[ModuleType],
                release_sha: str | None, dry_run: bool) -> dict[str, Any]:
    from .store.sqlite import connect

    results: list[dict] = []
    with _run_lock(path) as held:
        if not held:
            return {"ok": False, "error": _BUSY, "results": []}
        try:
            conn = connect(path, settings)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"could not open the database: {exc}",
                    "results": []}
        try:
            ctx = SqliteMigrationContext(connection=conn, release_sha=release_sha)
            if not ctx.table_exists(_LEDGER):
                raise _ledger_missing()
            settled = {r["id"] for r in ctx.fetch_all(
                f"SELECT id FROM {_LEDGER} WHERE status = ?", (APPLIED,))}
            _settle(_SqliteSession(conn), ctx, modules, settled, release_sha, dry_run, results)
        except LedgerMissing as exc:
            return {"ok": False, "error": str(exc), "results": results}
        except Exception as exc:  # noqa: BLE001
            logger.error("post-deploy run could not complete", exc_info=True)
            return {"ok": False, "error": f"run aborted: {exc}", "results": results}
        finally:
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
            except Exception:  # noqa: BLE001 - a closed connection has nothing to undo
                pass
            conn.close()
    return _report(results)


# --------------------------------------------------------------------------- entry


def run(release_sha: str | None = None, dry_run: bool = False,
        modules: list[ModuleType] | None = None) -> dict[str, Any]:
    """Settle everything outstanding. Returns a report; never raises."""
    try:
        modules = discover() if modules is None else modules
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"could not load migrations: {exc}", "results": []}
    try:
        settings = get_settings()
        if settings.uses_sqlite:
            from .store.sqlite import path_of

            return _run_sqlite(path_of(settings.database_url), settings, modules,
                               release_sha, dry_run)
    except Exception as exc:  # noqa: BLE001 - a malformed setting is reported, never raised
        return {"ok": False, "error": f"could not read the settings: {exc}", "results": []}
    return _run_postgres(modules, release_sha, dry_run)


def main(argv: Iterable[str]) -> int:
    parser = argparse.ArgumentParser(prog=f"{names.APP}-migrate --post-deploy",
                                     description="Settle post-deploy data migrations.")
    parser.add_argument("--release-sha", default=None,
                        help="The release being deployed, recorded against each outcome.")
    parser.add_argument("--dry-run", action="store_true",
                        help="Report what would run without touching anything.")
    parser.add_argument("--json", action="store_true", help="Emit the report as JSON.")
    args = parser.parse_args(list(argv))

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    report = run(release_sha=args.release_sha, dry_run=args.dry_run)

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        if report["error"]:
            print(f"post-deploy migrations: {report['error']}")
        for row in report["results"]:
            print(f"{row['status']:<16} {row['id']}  {row['title']}")
            if row["detail"]:
                print(f"{'':<16} {row['detail']}")
        if not report["results"] and not report["error"]:
            print("post-deploy migrations: nothing outstanding.")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
