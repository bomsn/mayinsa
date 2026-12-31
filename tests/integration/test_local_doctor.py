"""`doctor` as a user meets it: what it reports, and that it never writes the database
or creates one."""

from __future__ import annotations

import sqlite3
from pathlib import PurePosixPath, PureWindowsPath

import pytest

from mayinsa import config, migrate, migrate_sqlite
from mayinsa.local import doctor, startup
from mayinsa.names import APP, BINDING_FILE, DATA_DIR_ENV
from mayinsa.store import sqlite as sqlite_store

LEVEL = migrate_sqlite.shipped_level()


@pytest.fixture
def local(tmp_path, monkeypatch):
    """A local client's settings: a data dir with spaces and a non-ASCII name, no store
    named anywhere, run from a folder of the user's own."""
    data = tmp_path / "Données locales" / "mem data"
    work = tmp_path / "users-app"
    work.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setattr(config, "_local_mode", True)
    monkeypatch.setenv(DATA_DIR_ENV, str(data))
    for key in ("DATABASE_URL", "ENV_FILE"):
        monkeypatch.delenv(key, raising=False)
    config.get_settings.cache_clear()
    sqlite_store.close_connections()
    yield data
    sqlite_store.close_connections()
    config.get_settings.cache_clear()


def _lines(checks) -> list[str]:
    return [f"{c.status} {c.topic}: {c.text}" for c in checks]


def test_doctor_on_a_new_machine_creates_nothing(local):
    checks = doctor.run()
    assert not local.exists()  # not even the data dir
    db = local / "memory.db"
    assert _lines(checks)[:4] == [
        f"ok data dir: {local} (from {DATA_DIR_ENV})",
        f"ok settings: {local / 'config.env'} (none there)",
        # the fixture exports the data folder: an agent's server gets only its own config
        f"warn settings: {DATA_DIR_ENV} is set in this shell; an MCP client passes its "
        "processes only what its own config sets, or the agents use another store or "
        f"project (`{APP} install <client>` gives each client's processes this shell's "
        "data folder and project)",
        f"ok store: {db} (the data folder's own; not created yet: the first client start "
        "creates it at "
        f"schema level {LEVEL})"]
    assert not doctor.failed(checks)


def test_doctor_names_a_client_install_pinned_to_another_data_folder(local, tmp_path,
                                                                    monkeypatch):
    """A client connected from another terminal (or before the folder moved) works on
    another store; only doctor can see it, from the client's own files."""
    import json

    claude = tmp_path / "claude-config"
    claude.mkdir()
    other = tmp_path / "old data"
    (claude / ".claude.json").write_text(json.dumps({"mcpServers": {APP: {
        "type": "stdio", "command": str(tmp_path / "gone" / APP),
        "args": ["mcp", "--data-dir", str(other)]}}}), encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    lines = _lines(doctor.run())
    assert (f"warn claude-code server: {APP} uses the data folder {other}, this terminal "
            f"uses {local}: run install again") in lines, lines
    assert any(line.startswith("warn claude-code server: its command ") for line in lines)
    assert "warn claude-code hook: no session-start hook in " + str(
        claude / "settings.json") in lines
    assert not any(line.startswith("codex") for line in lines)  # nothing installed there


def test_doctor_reads_a_store_without_writing_it(local):
    startup.prepare()
    sqlite_store.close_connections()
    db = local / "memory.db"
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    before = db.read_bytes()
    checks = doctor.run()
    assert db.read_bytes() == before
    text = "\n".join(_lines(checks))
    for line in (f"ok schema: level {LEVEL} (this build: {LEVEL})", "ok journal: wal",
                 "ok integrity: ok", "ok data steps: all applied"):
        assert line in text
    assert not doctor.failed(checks)


@pytest.mark.parametrize(("level", "said"), [
    (LEVEL + 1, "another release made it; upgrade this client, or use that one")])
def test_doctor_fails_a_file_this_build_cannot_bring_up(local, level, said):
    local.mkdir(parents=True)
    conn = sqlite3.connect(local / "memory.db")
    conn.execute(f"PRAGMA user_version = {level}")
    conn.close()
    [line] = [line for line in _lines(doctor.run()) if " schema: " in line]
    assert line.startswith(f"fail schema: level {level}") and said in line


def test_doctor_fails_what_no_client_could_use_and_says_how_to_recover(local, tmp_path,
                                                                       monkeypatch):
    import os
    import stat

    # a file where the data folder should be
    local.parent.mkdir(parents=True)
    local.write_text("not a folder", encoding="utf-8")
    assert "fail data dir: " in "\n".join(_lines(doctor.run())) and "is a file" in "\n".join(
        _lines(doctor.run()))
    local.unlink()
    # a store that can't be written, and one that is damaged, with the way back named
    startup.prepare()
    sqlite_store.close_connections()
    db = local / "memory.db"
    (local / "memory.db.before-0010-20261024T120000Z.bak").write_bytes(db.read_bytes())
    os.chmod(db, stat.S_IREAD)
    try:
        said = "\n".join(_lines(doctor.run()))
        assert f"fail store: {db} is read-only" in said
        assert "ok backups: 1 beside it, the newest memory.db.before-0010-" in said
    finally:
        os.chmod(db, stat.S_IREAD | stat.S_IWRITE)
    whole = db.read_bytes()
    # damage the integrity check reports (a b-tree page whose type byte is wrong), and
    # damage that stops a read outright: both name the way back
    reported = None
    for page in range(2, len(whole) // 4096 + 1):
        damaged = bytearray(whole)
        damaged[(page - 1) * 4096] = 0x0D
        db.write_bytes(bytes(damaged))
        try:
            probe = sqlite3.connect(doctor.read_only_uri(db), uri=True)
            try:
                result = probe.execute("PRAGMA quick_check").fetchone()[0]
            finally:
                probe.close()
        except sqlite3.Error:
            continue
        if result != "ok":
            reported = page
            break
    assert reported, "no page whose damage the check reports"
    said = "\n".join(_lines(doctor.run()))
    assert "fail integrity: " in said and "to recover, move memory.db aside" in said
    db.write_bytes(whole[:4096] + b"\xff" * 8192 + whole[4096 + 8192:])
    said = "\n".join(_lines(doctor.run()))
    assert "fail store: can't be read" in said and "to recover, move memory.db aside" in said
    assert doctor.failed(doctor.run())


def test_a_store_another_program_holds_is_never_called_damaged(local, monkeypatch):
    """A locked store is whole: telling the user to move it aside would start an empty
    one in its place."""
    startup.prepare()
    sqlite_store.close_connections()
    monkeypatch.setenv("LOCK_TIMEOUT_MS", "200")
    config.get_settings.cache_clear()
    holder = sqlite3.connect(local / "memory.db", isolation_level=None)
    holder.execute("PRAGMA locking_mode = EXCLUSIVE")
    holder.execute("BEGIN EXCLUSIVE")
    try:
        said = "\n".join(_lines(doctor.run()))
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert "fail store: " in said and "the file looks whole" in said
    assert "move memory.db aside" not in said


def test_doctor_says_when_the_start_lock_cant_be_opened(local):
    import os
    import stat

    startup.prepare()
    sqlite_store.close_connections()
    lock = startup.lock_path((local / "memory.db").as_posix())  # named as the store's URL has it
    os.chmod(lock, stat.S_IREAD)  # read-only (a root-owned file, a read-only mount)
    try:
        text = "\n".join(_lines(doctor.run()))
    finally:
        os.chmod(lock, stat.S_IREAD | stat.S_IWRITE)
    assert f"fail startup: the start lock {lock} can't be opened" in text


def test_doctor_says_why_the_folders_database_is_not_used(local, tmp_path, monkeypatch):
    (tmp_path / "users-app" / ".env").write_text(
        "SECRET=x\nDATABASE_URL=postgresql://app:pw@db/app\n", encoding="utf-8")
    monkeypatch.setenv("DATABASE_URL", "postgresql://app:pw@db/app")
    config.get_settings.cache_clear()
    text = "\n".join(_lines(doctor.run()))
    assert ("users-app" in text and ".env names a database; local commands ignore this "
            "folder's .env") in text
    assert "the store comes from DATABASE_URL in the environment" in text
    assert "postgres at db/app (DATABASE_URL from the process environment)" in text
    assert "pw" not in text  # never a password
    # the data folder's config.env picks the store for local clients and quiets the warning
    local.mkdir(parents=True)
    (local / "config.env").write_text(
        "DATABASE_URL=sqlite:///" + (local / "memory.db").as_posix() + "\n", encoding="utf-8")
    config.get_settings.cache_clear()
    text = "\n".join(_lines(doctor.run()))
    assert f"DATABASE_URL from {local / 'config.env'}" in text
    assert "the store comes from DATABASE_URL" not in text


@pytest.mark.postgres_only
def test_doctor_checks_a_postgres_store_the_way_a_client_will_meet_it(db, local, tmp_path,
                                                                      monkeypatch):
    from urllib.parse import urlsplit, urlunsplit

    from mayinsa import db as pg
    from mayinsa.core import service
    from tests.conftest import _ensure_database

    def report(url: str) -> str:
        monkeypatch.setenv("DATABASE_URL", url)
        config.get_settings.cache_clear()
        pg.close_pool()
        try:
            return "\n".join(_lines(doctor.run()))
        finally:
            pg.close_pool()

    repo = tmp_path / "users-app"
    (repo / ".git").mkdir()
    monkeypatch.setenv("DATABASE_URL", db.url)
    config.get_settings.cache_clear()
    service.create_project("doctor-bound", None, None, None)
    (repo / BINDING_FILE).write_text('project = "doctor-bound"\n', encoding="utf-8")
    good = report(db.url)
    level = migrate.schema_levels()[1]
    assert f"ok schema: level {level} (this build: {level})" in good
    where = urlsplit(db.url)  # whichever test database the suite was given
    assert (f"ok store: postgres at {where.hostname}:{where.port}{where.path} (DATABASE_URL "
            "from the process environment); migrated by its server's deploy") in good
    assert 'ok binding: project "doctor-bound"' in good and "doesn't exist" not in good
    (repo / BINDING_FILE).write_text('project = "doctor-unknown"\n', encoding="utf-8")
    assert f"doesn't exist yet: `{APP} bind doctor-unknown` creates it" in report(db.url)

    empty = urlunsplit(urlsplit(db.url)._replace(path="/fg_local_empty_test"))
    _ensure_database(empty)
    assert f"fail store: postgres at {where.hostname}:{where.port}/fg_local_empty_test" in report(empty)
    assert f"holds no {APP} tables" in report(empty)
    gone = report("postgresql://app:s3cret-pw@nowhere.invalid:5432/nowhere_test")
    assert "fail store: postgres at nowhere.invalid:5432/nowhere_test" in gone
    assert "can't be reached (OperationalError" in gone and "s3cret-pw" not in gone


def test_a_read_only_uri_names_drives_shares_and_posix_paths_as_sqlite_reads_them():
    assert doctor.read_only_uri(PureWindowsPath(r"C:\Users\Ana Ö\memory.db")) == (
        "file:///C:/Users/Ana%20%C3%96/memory.db?mode=ro")
    assert doctor.read_only_uri(PureWindowsPath(r"\\nas\share\fg\memory.db")) == (
        "file:////nas/share/fg/memory.db?mode=ro")
    assert doctor.read_only_uri(PurePosixPath("/home/ana/x y/m.db")) == (
        "file:///home/ana/x%20y/m.db?mode=ro")
