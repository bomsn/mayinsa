"""A local client brings its store up to its own build before serving it: both migration
stages under one lock, so clients starting at once (one per agent session) migrate a
file once, an old file is backed up and migrated through both stages, and a build older
than the file refuses it instead of writing a shape it doesn't know."""

from __future__ import annotations

import multiprocessing as mp
import re
import sqlite3
import threading
import types
from pathlib import Path

import pytest

from mayinsa import config, migrate, migrate_sqlite, names, oslock, post_deploy
from mayinsa.local import startup
from mayinsa.migrations import post_deploy as post_deploy_modules
from mayinsa.store import sqlite as sqlite_store


@pytest.fixture
def local_file(tmp_path, monkeypatch):
    path = tmp_path / "data" / "memory.db"
    monkeypatch.setenv("DATABASE_URL", "sqlite:///" + path.as_posix())
    config.get_settings.cache_clear()
    sqlite_store.close_connections()
    yield path
    sqlite_store.close_connections()
    config.get_settings.cache_clear()


def _rows(path: Path, sql: str) -> list[tuple]:
    conn = sqlite3.connect(path)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def test_clients_starting_at_once_on_a_new_machine_migrate_the_file_once(tmp_path):
    data = tmp_path / "fresh-data-dir"  # does not exist yet: the first start creates it
    ctx = mp.get_context("spawn")
    ready, go, out = ctx.Queue(), ctx.Event(), ctx.Queue()
    from tests.integration._local_worker import start

    procs = [ctx.Process(target=start, args=(str(data), ready, go, out)) for _ in range(4)]
    for p in procs:
        p.start()
    for _ in procs:
        ready.get(timeout=120)
    go.set()
    results = [out.get(timeout=120) for _ in procs]
    for p in procs:
        p.join(timeout=60)
    assert [r["error"] for r in results] == [None] * 4
    db = data / "memory.db"
    assert {r["database"] for r in results} == {db.as_posix()}
    # one start applied the shipped migrations; the others waited for the lock and found it done
    expected = [f.stem for f in migrate_sqlite.schema_files()]
    assert sorted(r["applied"] for r in results) == [[], [], [], expected]
    assert all(r["problems"] == [] for r in results)
    # and one ran the data steps
    since = [m.ID for m in post_deploy_modules.discover()]
    assert sorted(r["data_steps"] for r in results) == [[], [], [], ["applied"] * len(since)]
    assert _rows(db, "SELECT version FROM fg_migrations ORDER BY version") == [
        (v,) for v in expected]
    assert _rows(db, "PRAGMA user_version") == [(migrate_sqlite.shipped_level(),)]
    assert sorted(_rows(db, "SELECT id, status FROM fg_deploy_migrations")) == [
        (m, "applied") for m in sorted(since)]
    # a new file has nothing to back up
    assert not list(data.glob("*.bak"))


_PROBE_SQL = "CREATE TABLE fg_probe_next (id integer PRIMARY KEY, note text NOT NULL);\n"


def _shipping_next_level(tmp_path, monkeypatch, data_step) -> tuple[int, str]:
    """This build ships one schema level ahead of the current build and a new data step."""
    folder = tmp_path / "shipped"
    folder.mkdir(exist_ok=True)
    shipped = migrate_sqlite.schema_files()
    nxt = migrate_sqlite.shipped_level() + 1
    stem = f"{nxt:04d}_probe"
    for f in shipped:
        (folder / f.name).write_text(f.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
    (folder / f"{stem}.sql").write_text(_PROBE_SQL, encoding="utf-8", newline="\n")
    monkeypatch.setattr(migrate_sqlite, "schema_files",
                        lambda: sorted(folder.iterdir(), key=lambda f: f.name))
    real = post_deploy_modules.discover()
    monkeypatch.setattr(post_deploy, "discover", lambda: [*real, data_step])
    return nxt, stem


def _step(fail_first: bool = False) -> types.ModuleType:
    step = types.ModuleType("m2099_01_01_probe_note")
    step.ID, step.TITLE, step.DIALECTS = "2099_01_01_probe_note", "Note the probe", ("sqlite",)
    step.calls = 0
    step.precondition = lambda ctx: None

    def forward(ctx):
        step.calls += 1
        if fail_first and step.calls == 1:
            raise RuntimeError("the disk said no")
        ctx.execute("INSERT INTO fg_probe_next (note) VALUES ('stage 2 ran')")
        return "1 note"

    def verify(ctx):
        if not ctx.fetch_one("SELECT 1 AS ok FROM fg_probe_next"):
            raise AssertionError("no note")

    step.forward, step.verify = forward, verify
    return step


def test_an_old_file_is_backed_up_then_brought_through_both_stages(local_file, tmp_path,
                                                                    monkeypatch):
    cur_level = migrate_sqlite.shipped_level()
    expected = [f.stem for f in migrate_sqlite.schema_files()]
    first = startup.prepare()
    assert first.applied == expected
    from mayinsa.core import service

    saved = service.remember(project="acme", niche=None, type="idea", create_missing=True,
                             content=f"An idea written at schema level {cur_level}.")
    sqlite_store.close_connections()

    step = _step()
    nxt, stem = _shipping_next_level(tmp_path, monkeypatch, step)
    done = startup.prepare()
    assert done.applied == [stem] and done.problems == []
    assert [(r["id"], r["status"]) for r in done.data_steps] == [(step.ID, post_deploy.APPLIED)]
    assert _rows(local_file, "PRAGMA user_version") == [(nxt,)]
    assert _rows(local_file, "SELECT note FROM fg_probe_next") == [("stage 2 ran",)]
    # the copy taken first is the file as it was: cur_level, with the idea in it
    backups = list(local_file.parent.glob(f"memory.db.before-{stem}-*.bak"))
    assert len(backups) == 1
    assert _rows(backups[0], "PRAGMA user_version") == [(cur_level,)]
    assert _rows(backups[0], "SELECT count(*) FROM sqlite_master WHERE name = "
                             "'fg_probe_next'") == [(0,)]
    assert _rows(backups[0], f"SELECT content FROM fg_memories WHERE id = '{saved.id}'") == [
        (f"An idea written at schema level {cur_level}.",)]
    # and a start after that has nothing left to do
    again = startup.prepare()
    assert (again.applied, again.data_steps, step.calls) == ([], [], 1)


def test_a_client_starting_during_another_clients_data_step_waits_for_it(local_file, tmp_path,
                                                                         monkeypatch):
    """The start lock covers both stages: a second client never serves a store whose
    data step is still running, and never reports the first one's run as its problem."""
    startup.prepare()
    step = _step()
    began, release = threading.Event(), threading.Event()
    forward = step.forward

    def slow_forward(ctx):
        began.set()
        release.wait(10)
        return forward(ctx)

    step.forward = slow_forward
    _shipping_next_level(tmp_path, monkeypatch, step)
    results: dict[str, startup.Prepared] = {}
    first = threading.Thread(target=lambda: results.update(first=startup.prepare()))
    first.start()
    assert began.wait(10)
    second = threading.Thread(target=lambda: results.update(second=startup.prepare()))
    second.start()
    second.join(0.5)
    assert second.is_alive()  # waiting on the lock, not serving
    release.set()
    first.join(10)
    second.join(10)
    assert [(r["id"], r["status"]) for r in results["first"].data_steps] == [
        (step.ID, post_deploy.APPLIED)]
    assert (results["second"].applied, results["second"].data_steps,
            results["second"].problems) == ([], [], [])


def test_a_backup_cut_short_leaves_no_file_that_looks_whole(local_file, tmp_path, monkeypatch):
    """A session closed while its server starts can stop a copy halfway: the copy only
    takes its .bak name once it is complete."""
    cur_level = migrate_sqlite.shipped_level()
    startup.prepare()
    _, stem = _shipping_next_level(tmp_path, monkeypatch, _step())

    def cut_short(src, dst):
        raise OSError("the process was ended")

    monkeypatch.setattr(migrate_sqlite.os, "replace", cut_short)
    with pytest.raises(OSError, match="the process was ended"):
        startup.prepare()
    assert sorted(p.name for p in local_file.parent.glob("memory.db.before-*")) == []
    assert _rows(local_file, "PRAGMA user_version") == [(cur_level,)]  # nothing migrated either
    monkeypatch.undo()
    _, stem = _shipping_next_level(tmp_path, monkeypatch, _step())
    monkeypatch.setenv("DATABASE_URL", "sqlite:///" + local_file.as_posix())
    config.get_settings.cache_clear()
    assert startup.prepare().applied == [stem]
    (backup,) = local_file.parent.glob(f"memory.db.before-{stem}-*")
    assert backup.name.endswith(".bak") and _rows(backup, "PRAGMA user_version") == [(cur_level,)]


def test_a_data_step_that_fails_is_recorded_and_retried_by_the_next_start(local_file,
                                                                          tmp_path, monkeypatch):
    startup.prepare()
    step = _step(fail_first=True)
    _, stem = _shipping_next_level(tmp_path, monkeypatch, step)
    failed = startup.prepare()  # the schema is in place; the service still starts
    assert failed.applied == [stem]
    assert [p for p in failed.problems if step.ID in p] == [
        f"data migration {step.ID} failed: RuntimeError: the disk said no (retried at the "
        "next start)"]
    assert _rows(local_file, f"SELECT status FROM fg_deploy_migrations WHERE id = '{step.ID}'"
                 ) == [("failed",)]
    retried = startup.prepare()
    assert [(r["id"], r["status"]) for r in retried.data_steps] == [(step.ID, post_deploy.APPLIED)]
    assert retried.problems == []


def test_a_build_older_than_the_file_refuses_it_and_changes_nothing(local_file, tmp_path,
                                                                    monkeypatch):
    cur_level = migrate_sqlite.shipped_level()
    expected = [f.stem for f in migrate_sqlite.schema_files()]
    startup.prepare()
    nxt, stem = _shipping_next_level(tmp_path, monkeypatch, _step())
    startup.prepare()  # a newer client migrated the file to nxt
    monkeypatch.undo()  # this client ships cur_level
    monkeypatch.setenv("DATABASE_URL", "sqlite:///" + local_file.as_posix())
    config.get_settings.cache_clear()
    before = local_file.read_bytes()
    with pytest.raises(migrate.SchemaTooNew, match=f"level {nxt} but this build only knows up to "
                                                   f"{cur_level}.*Upgrade this client"):
        startup.prepare()
    assert local_file.read_bytes() == before
    assert _rows(local_file, "SELECT version FROM fg_migrations ORDER BY 1") == [
        (v,) for v in [*expected, stem]]


def test_a_start_waits_for_another_and_says_so_when_it_never_finishes(local_file):
    expected = [f.stem for f in migrate_sqlite.schema_files()]
    lock = startup.lock_path(str(local_file))
    local_file.parent.mkdir(parents=True)
    with oslock.exclusive(lock) as held:  # another client is preparing (or is stuck)
        assert held
        with pytest.raises(startup.StartupError, match=re.escape(
                f"another process has been preparing {local_file.as_posix()} for 0s")):
            startup.prepare(wait=0.3)
        assert not local_file.exists()  # nothing was touched meanwhile
    assert startup.prepare(wait=0.3).applied == expected


def test_a_start_with_nothing_to_do_never_waits_on_a_writer(local_file):
    """Every client start comes through here: on a file already at this build, one
    holding the write lock (an import, a long data step, another session's write) must
    not hold the start up, or a read command and a new session's first call would wait
    it out and fail."""
    startup.prepare()
    holder = sqlite3.connect(local_file, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        sqlite_store.close_connections()
        config.get_settings.cache_clear()
        import time

        started = time.monotonic()
        assert startup.prepare().applied == []
        assert time.monotonic() - started < 3  # the busy wait is 10 s: it never waited
        from mayinsa.core import service

        assert {"global"} <= {p["slug"] for p in service.list_projects()}  # and a read works
    finally:
        holder.execute("ROLLBACK")
        holder.close()


def test_a_start_that_waits_says_so_and_who_it_waits_for(local_file):
    lock = startup.lock_path(str(local_file))
    local_file.parent.mkdir(parents=True)
    Path(f"{lock}.pid").write_text("4242", encoding="utf-8")
    said: list[str] = []
    with oslock.exclusive(lock) as held:
        assert held
        with pytest.raises(startup.StartupError, match=re.escape(
                "another process (process 4242, if it is still running) has been preparing")):
            startup.prepare(wait=startup.SAY_AFTER_SECONDS + 0.3, on_wait=said.append)
    assert said == [f"waiting for another process preparing {local_file.as_posix()} "
                    "(process 4242, if it is still running)..."]
    startup.prepare(on_wait=said.append)  # the lock free: no word, and it records itself
    assert len(said) == 1
    assert Path(f"{lock}.pid").read_text(encoding="utf-8") == str(__import__("os").getpid())


def test_a_generic_database_url_that_fails_leads_with_the_way_out(tmp_path, monkeypatch):
    """A DATABASE_URL a dev shell exports for some application reaches a local client:
    when the store it names can't be used, the answer starts with how to choose the
    memory store, not with that application's database's problem."""
    monkeypatch.setattr(config, "_local_mode", True)
    monkeypatch.setenv(names.DATA_DIR_ENV, str(tmp_path / "data"))
    monkeypatch.setenv("DATABASE_URL", "postgresql://app:pw@127.0.0.1:1/myapp")
    config.get_settings.cache_clear()
    from mayinsa import db as pg

    pg.close_pool()  # a connection an earlier test left open would answer for the old URL
    try:
        with pytest.raises(startup.StartupError) as said:
            startup.prepare()
        text = str(said.value)
        line = "DATABASE_URL=sqlite:///" + (tmp_path / "data" / "memory.db").as_posix()
        assert text.startswith("DATABASE_URL from the process environment names this store; "
                               f"if it isn't your memory store, add the line {line} to "
                               f"{tmp_path / 'data' / 'config.env'} (every local process "
                               "reads it")
        assert "pw" not in text  # the password never reaches the words
    finally:
        config.get_settings.cache_clear()
        pg.close_pool()


@pytest.mark.postgres_only
def test_a_server_store_is_only_checked_never_migrated_by_a_local_client(db, tmp_path):
    done = startup.prepare()
    assert (done.database, done.applied, done.data_steps) == ("postgres", [], [])


@pytest.mark.postgres_only
def test_a_database_without_the_schema_is_refused_never_migrated(db, monkeypatch):
    """A DATABASE_URL exported for some application reaches a local client too: a
    database with none of this service's tables is refused in words, and nothing is
    created."""
    from urllib.parse import urlsplit, urlunsplit

    import psycopg

    from mayinsa import db as pg
    from tests.conftest import _ensure_database

    where = urlsplit(db.url)
    empty = urlunsplit(where._replace(path="/fg_local_empty_test"))
    _ensure_database(empty)
    monkeypatch.setenv("DATABASE_URL", empty)
    config.get_settings.cache_clear()
    pg.close_pool()
    try:
        with pytest.raises(startup.StartupError, match=re.escape(
                f"postgres at {where.hostname}:{where.port}/fg_local_empty_test (DATABASE_URL from the "
                f"process environment) holds no {names.APP} tables, and a local client never "
                "migrates a server's database")):
            startup.prepare()
    finally:
        pg.close_pool()
        config.get_settings.cache_clear()
    with psycopg.connect(empty) as conn:
        assert conn.execute("SELECT count(*) FROM information_schema.tables "
                            "WHERE table_name LIKE 'fg%'").fetchone()[0] == 0
