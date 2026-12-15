"""Two-stage migrations: the post-deploy runner's guarantees and the schema-level guard."""

from __future__ import annotations

import logging
import types
import uuid

import psycopg
import pytest

from mayinsa import migrate, post_deploy
from mayinsa.config import get_settings
from mayinsa.migrations.post_deploy import Defer
from tests.sql import dialect, fetch_one, separate_transaction, tx


@pytest.fixture()
def scratch(db):
    """A throwaway table for migrations to write into, plus cleanup of their ledger rows."""
    table = f"fg_test_pd_{uuid.uuid4().hex[:8]}"
    with tx() as cur:
        cur.execute(f"CREATE TABLE {table} (n int)")
    ids: list[str] = []
    yield table, ids
    with tx() as cur:
        cur.execute(f"DROP TABLE IF EXISTS {table}")
        cur.execute("DELETE FROM fg_deploy_migrations WHERE id = ANY(%s)", (ids,))


def _migration(ids, table, *, precondition=None, verify=None):
    mid = f"test_{uuid.uuid4().hex[:10]}"
    ids.append(mid)
    module = types.ModuleType(mid)
    module.ID, module.TITLE = mid, "test migration"
    module.DIALECTS = ("postgres", "sqlite")
    module.calls = 0

    def forward(ctx):
        module.calls += 1
        ctx.execute(f"INSERT INTO {table} (n) VALUES (1)")
        return "inserted one row"

    module.precondition = precondition or (lambda ctx: None)
    module.forward = forward
    module.verify = verify or (lambda ctx: None)
    return module


def _count(table) -> int:
    return fetch_one(f"SELECT count(*) AS n FROM {table}")["n"]


def _ledger(mid) -> dict | None:
    return fetch_one("SELECT * FROM fg_deploy_migrations WHERE id = %s", (mid,))


def test_applies_once_and_is_idempotent(scratch):
    table, ids = scratch
    m = _migration(ids, table)
    first = post_deploy.run(release_sha="abc123", modules=[m])
    assert first["ok"] and first["results"][0]["status"] == post_deploy.APPLIED
    again = post_deploy.run(release_sha="def456", modules=[m])
    assert again["results"][0]["status"] == post_deploy.ALREADY
    assert _count(table) == 1 and m.calls == 1
    row = _ledger(m.ID)
    assert row["status"] == "applied" and row["release_sha"] == "abc123"
    assert row["detail"] == "inserted one row"


def test_failed_verify_rolls_back_the_data_and_is_retried(scratch):
    table, ids = scratch

    def reject(ctx):
        raise ValueError("outcome not what was owed")

    m = _migration(ids, table, verify=reject)
    report = post_deploy.run(modules=[m])
    assert report["ok"] is False and report["results"][0]["status"] == post_deploy.FAILED
    assert _count(table) == 0  # forward's write rolled back with the failed verify
    assert "outcome not what was owed" in _ledger(m.ID)["detail"]

    m.verify = lambda ctx: None  # the fix ships in the next release
    retry = post_deploy.run(modules=[m])
    assert retry["ok"] and retry["results"][0]["status"] == post_deploy.APPLIED
    assert _count(table) == 1


def test_precondition_defers_without_running(scratch):
    table, ids = scratch
    m = _migration(ids, table,
                   precondition=lambda ctx: Defer("new code not live yet", awaiting_person=True))
    report = post_deploy.run(modules=[m])
    row = report["results"][0]
    assert report["ok"] and row["status"] == post_deploy.DEFERRED and row["awaiting_person"]
    assert m.calls == 0 and _count(table) == 0
    assert _ledger(m.ID)["status"] == "deferred"
    # a deferral is reconsidered next run, not treated as settled
    m.precondition = lambda ctx: None
    assert post_deploy.run(modules=[m])["results"][0]["status"] == post_deploy.APPLIED


def test_dry_run_touches_nothing(scratch):
    table, ids = scratch
    m = _migration(ids, table)
    report = post_deploy.run(dry_run=True, modules=[m])
    assert report["results"][0]["status"] == post_deploy.WOULD_RUN
    assert m.calls == 0 and _ledger(m.ID) is None


@pytest.mark.postgres_only  # the run's advisory lock; SQLite's twin holds the file's lock
def test_concurrent_run_is_refused(scratch):
    table, ids = scratch
    m = _migration(ids, table)
    with psycopg.connect(get_settings().database_url, autocommit=True) as holder:
        holder.execute("SELECT pg_advisory_lock(%s)", (post_deploy._ADVISORY_LOCK_KEY,))
        report = post_deploy.run(modules=[m])
    assert report["ok"] is False and "already" in report["error"]
    assert m.calls == 0


@pytest.mark.sqlite_only
def test_a_concurrent_run_on_a_sqlite_file_is_refused(scratch):
    """A run holds the store's post-deploy lock (an OS lock beside the file, released if
    its process dies); a second runner says so and applies nothing."""
    from mayinsa.store import sqlite_path

    table, ids = scratch
    m = _migration(ids, table)
    with post_deploy._run_lock(sqlite_path(get_settings().database_url)) as held:
        assert held
        report = post_deploy.run(modules=[m])
    assert report["ok"] is False and "already settling" in report["error"]
    assert m.calls == 0 and _ledger(m.ID) is None
    assert post_deploy.run(modules=[m])["results"][0]["status"] == post_deploy.APPLIED


@pytest.mark.sqlite_only
def test_a_live_writer_holding_the_file_fails_a_step_not_the_run(scratch, monkeypatch):
    """Steps take the write lock one at a time, so the live server keeps writing between
    them; a step that can't get the lock within the busy timeout fails alone and is
    retried on the next run."""
    from mayinsa.store import sqlite

    table, ids = scratch
    m = _migration(ids, table)
    monkeypatch.setenv("LOCK_TIMEOUT_MS", "300")
    get_settings.cache_clear()
    try:
        with separate_transaction():
            report = post_deploy.run(modules=[m])
        assert report["error"] is None and report["results"][0]["status"] == post_deploy.FAILED
        assert m.calls == 0 and _count(table) == 0
        assert post_deploy.run(modules=[m])["results"][0]["status"] == post_deploy.APPLIED
    finally:
        monkeypatch.delenv("LOCK_TIMEOUT_MS")
        get_settings.cache_clear()
        sqlite.close_connections()


def test_a_run_aborted_partway_reports_what_it_settled(scratch):
    """A lost connection aborts the run, but the report still lists the steps it
    applied, as the ledger does."""
    table, ids = scratch
    first, second = _migration(ids, table), _migration(ids, table)

    def lose_the_connection(ctx):
        ctx.connection.close()

    second.precondition = lose_the_connection
    report = post_deploy.run(modules=[first, second])
    assert report["ok"] is False and report["error"].startswith("run aborted")
    assert [r["status"] for r in report["results"]] == [post_deploy.APPLIED]
    assert _ledger(first.ID)["status"] == "applied"


def test_a_step_whose_transaction_is_lost_takes_only_itself(scratch):
    """A step whose whole transaction is rolled back under it (SQLite does that on a
    full disk or an I/O error) loses its own work; earlier steps stay applied, and the
    failure is recorded."""
    table, ids = scratch
    first, second = _migration(ids, table), _migration(ids, table)

    def lost(ctx):
        ctx.execute(f"INSERT INTO {table} (n) VALUES (2)")
        ctx.execute("ROLLBACK")
        raise RuntimeError("disk full")

    second.forward = lost
    report = post_deploy.run(modules=[first, second])
    assert [r["status"] for r in report["results"]] == [post_deploy.APPLIED, post_deploy.FAILED]
    assert _ledger(first.ID)["status"] == "applied" and _ledger(second.ID)["status"] == "failed"
    assert "disk full" in _ledger(second.ID)["detail"]
    assert _count(table) == 1  # the first step's row; the lost step's row is gone


def test_a_step_written_for_another_store_is_recorded_failed_never_skipped(scratch):
    table, ids = scratch
    m = _migration(ids, table)
    other = "postgres" if dialect() == "sqlite" else "sqlite"
    m.DIALECTS = (other,)
    report = post_deploy.run(modules=[m])
    row = report["results"][0]
    assert report["ok"] is False and row["status"] == post_deploy.FAILED
    assert f"does not run on a {dialect()} store" in row["detail"]
    assert m.calls == 0 and _count(table) == 0
    assert _ledger(m.ID)["status"] == "failed"


@pytest.mark.sqlite_only
def test_a_sqlite_store_starts_with_the_postgres_era_steps_settled(db):
    """The baseline holds the outcome of the data steps written before the SQLite store;
    the ledger says so from the first run, and a run applies nothing twice."""
    from mayinsa.migrate_sqlite import SETTLED_BY_BASELINE

    rows = {r["id"]: r for r in [fetch_one("SELECT * FROM fg_deploy_migrations WHERE id = %s",
                                           (mid,)) for mid in SETTLED_BY_BASELINE] if r}
    assert set(rows) == set(SETTLED_BY_BASELINE)
    assert all(r["status"] == "applied" and "SQLite baseline" in r["detail"]
               for r in rows.values())
    report = post_deploy.run()
    assert report["ok"] and {r["status"] for r in report["results"]} == {post_deploy.ALREADY}


def test_shipped_post_deploy_package_discovers_cleanly(db):
    from mayinsa.migrations.post_deploy import discover

    discover()  # every shipped module honours the contract, with unique ids


@pytest.mark.postgres_only  # Postgres' ledger of levels; test_sqlite_migrate covers SQLite's
def test_schema_level_guard(db, caplog):
    db_level, shipped = migrate.schema_levels()
    assert db_level == shipped >= 9
    with tx() as cur:
        cur.execute("INSERT INTO fg_migrations (version, checksum) VALUES ('9999_future', 'x')")
    try:
        with pytest.raises(migrate.SchemaTooNew):
            migrate.check_schema_compatible(strict=True)
        with caplog.at_level(logging.WARNING, logger="mayinsa.migrate"):
            migrate.check_schema_compatible(strict=False)  # server mode: warn, keep serving
        assert "newer release" in caplog.text
    finally:
        with tx() as cur:
            cur.execute("DELETE FROM fg_migrations WHERE version = '9999_future'")


@pytest.mark.postgres_only  # Postgres roles
def test_new_tables_are_granted_to_the_least_privilege_role(db):
    """A table created after scripts/fg_role.sql ran must still be usable by the app
    role, or production breaks until someone remembers to re-run the script."""
    if not fetch_one("SELECT 1 AS ok FROM pg_roles WHERE rolname = 'foreground_app'"):
        pytest.skip("no foreground_app role on this server")
    for table in ("fg_deploy_migrations", "fg_links", "fg_agent_keys",
                  "fg_board", "fg_board_trail", "fg_notes"):
        row = fetch_one(
            "SELECT has_table_privilege('foreground_app', %s, 'SELECT,INSERT,UPDATE,DELETE') AS ok",
            (table,),
        )
        assert row["ok"] is True, table


@pytest.mark.postgres_only
def test_board_and_notes_item_no_columns_are_bigint(db):
    """item_no supports up to 2**53 (refs.MAX_ITEM_NO), so board/trail/notes must use bigint."""
    for table in ("fg_board", "fg_board_trail", "fg_notes"):
        row = fetch_one(
            "SELECT data_type FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = %s AND column_name = 'item_no'",
            (table,),
        )
        assert row and row["data_type"] == "bigint", (table, row)
