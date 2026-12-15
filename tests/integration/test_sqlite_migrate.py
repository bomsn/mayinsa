"""The schema stage on a SQLite file: what it promises a local user whose clients upgrade
on their own. Each file is applied once and recorded, the file is backed up before a
change (as it was, not as the run left it), a failed file changes nothing, an edited
file is refused, and a database a newer client migrated is refused in strict mode."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from mayinsa import migrate, migrate_sqlite
from mayinsa.config import get_settings
from mayinsa.store.sqlite import SQLiteStore, read_only_uri


def _rows(path: Path, sql: str) -> list[tuple]:
    conn = sqlite3.connect(path)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _with_level(monkeypatch, tmp_path: Path, name: str, sql: str) -> None:
    extra = tmp_path / "extra" / name
    extra.parent.mkdir(exist_ok=True)
    extra.write_text(sql, encoding="utf-8", newline="\n")
    shipped = migrate_sqlite.schema_files()
    monkeypatch.setattr(migrate_sqlite, "schema_files", lambda: [*shipped, extra])


def test_a_fresh_file_is_migrated_once_and_knows_its_level(tmp_path):
    path = tmp_path / "fg.db"
    settings = get_settings()
    assert migrate_sqlite.database_level(str(path), settings) == 0
    assert not path.exists()  # asking for the level creates nothing
    assert migrate_sqlite.apply(str(path), settings) == [
        "0010_v2_baseline", "0011_agent_identity", "0013_board", "0014_notes"]
    assert migrate_sqlite.apply(str(path), settings) == []
    assert migrate_sqlite.database_level(str(path), settings) == 14
    assert _rows(path, "SELECT version FROM fg_migrations ORDER BY version") == [
        ("0010_v2_baseline",), ("0011_agent_identity",), ("0013_board",), ("0014_notes",)]
    assert list(tmp_path.glob("*.bak")) == []  # nothing to back up on a fresh file
    assert _rows(path, "SELECT slug FROM fg_projects") == [("global",)]


def test_reading_the_level_writes_nothing_and_still_reads_a_file_a_writer_died_on(tmp_path):
    """The level is read read-only (an empty file keeps its 0 bytes: the store's own
    connection would write a WAL header); a file left with a hot rollback journal (a
    writer killed outside WAL mode) can't be read read-only, so it is read as any open
    reads it, which rolls the journal back."""
    import subprocess
    import sys

    settings = get_settings()
    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")
    assert migrate_sqlite.database_level(str(empty), settings) == 0
    assert empty.read_bytes() == b""

    path = tmp_path / "fg.db"
    migrate_sqlite.apply(str(path), settings)
    died = ("import os, sqlite3, sys\n"
            "c = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
            "c.execute('PRAGMA journal_mode = DELETE')\n"
            "c.execute('BEGIN IMMEDIATE')\n"
            "c.execute(\"UPDATE fg_projects SET description = 'half written'\")\n"
            "c.execute('PRAGMA cache_spill = 1')\n"
            "[c.execute('INSERT INTO fg_migrations (version, checksum) VALUES (?, ?)', "
            "(f'x{i}', 'y' * 900)) for i in range(4000)]\n"
            "os._exit(1)\n")
    subprocess.run([sys.executable, "-c", died, str(path)], timeout=60)
    journal = Path(f"{path}-journal")
    assert journal.exists() and journal.stat().st_size > 0  # the writer left it hot
    # a read-only file with that journal can't be recovered here: said as what it is (it
    # used to read "this SQLite build has no JSON functions"). A copy under a path this
    # process never opened: the store checks a file's features on its first open only.
    import os
    import shutil
    import stat

    frozen = tmp_path / "frozen.db"
    shutil.copyfile(path, frozen)
    shutil.copyfile(journal, f"{frozen}-journal")
    os.chmod(frozen, stat.S_IREAD)
    try:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            migrate_sqlite.database_level(str(frozen), settings)
    finally:
        os.chmod(frozen, stat.S_IREAD | stat.S_IWRITE)
    assert migrate_sqlite.database_level(str(path), settings) == 14
    assert not journal.exists()  # the level read rolled it back (no later open did)
    ro = sqlite3.connect(read_only_uri(path), uri=True)
    try:
        assert ro.execute("SELECT count(*) FROM fg_migrations").fetchone() == (4,)
    finally:
        ro.close()


def test_a_change_to_a_file_with_data_is_backed_up_first(tmp_path, monkeypatch):
    path = tmp_path / "fg.db"
    settings = get_settings()
    migrate_sqlite.apply(str(path), settings)
    with SQLiteStore(settings, str(path)).write() as tx:
        tx.insert_project("kept", "Kept", None, {})
    nxt = migrate_sqlite.shipped_level() + 1
    stem = f"{nxt:04d}_test_level"
    _with_level(monkeypatch, tmp_path, f"{stem}.sql",
                "CREATE TABLE fg_test_level (x integer);\n"
                "INSERT INTO fg_test_level VALUES (1);\n")
    assert migrate_sqlite.apply(str(path), settings) == [stem]
    [backup] = tmp_path.glob(f"fg.db.before-{stem}-*.bak")
    # the copy is the file as it was before the change: the data, not the new table
    assert ("kept",) in _rows(backup, "SELECT slug FROM fg_projects")
    assert _rows(backup, "SELECT name FROM sqlite_master WHERE name = 'fg_test_level'") == []
    assert _rows(path, "SELECT x FROM fg_test_level") == [(1,)]
    assert migrate_sqlite.database_level(str(path), settings) == nxt


def test_upgrading_a_level_10_sqlite_file_to_level_11_backs_up_and_preserves_rows(tmp_path, monkeypatch):
    """A real level-10 store (baseline only) upgrades cleanly to level 11 with a backup
    and leaves pre-existing rows with agent IS NULL."""
    path = tmp_path / "v10.db"
    settings = get_settings()
    shipped = migrate_sqlite.schema_files()
    only_10 = [p for p in shipped if p.stem == "0010_v2_baseline"]
    assert len(only_10) == 1
    monkeypatch.setattr(migrate_sqlite, "schema_files", lambda: only_10)
    assert migrate_sqlite.apply(str(path), settings) == ["0010_v2_baseline"]
    assert migrate_sqlite.database_level(str(path), settings) == 10
    conn = sqlite3.connect(path)
    try:
        pid = conn.execute("SELECT id FROM fg_projects WHERE slug = 'global'").fetchone()[0]
        tid = conn.execute("SELECT id FROM fg_types WHERE project_id = ? LIMIT 1", (pid,)).fetchone()[0]
        conn.execute(
            "INSERT INTO fg_memories (id, project_id, type_id, item_no, content, metadata, "
            "dedup_hash, fields, status, origin, valid_from, recorded_at, created_at, updated_at) "
            "VALUES ('11111111-1111-4111-8111-111111111111', ?, ?, 1, 'Keep pre-F1 row', '{}', "
            "X'010203', '{}', 'active', 'user', '2026-12-01T00:00:00.000000Z', "
            "'2026-12-01T00:00:00.000000Z', '2026-12-01T00:00:00.000000Z', "
            "'2026-12-01T00:00:00.000000Z')", (pid, tid),
        )
        conn.commit()
    finally:
        conn.close()

    # Now restore full shipped migrations (level 14) and upgrade
    monkeypatch.setattr(migrate_sqlite, "schema_files", lambda: shipped)
    assert migrate_sqlite.apply(str(path), settings) == [
        "0011_agent_identity", "0013_board", "0014_notes"]
    assert migrate_sqlite.database_level(str(path), settings) == 14
    [backup] = tmp_path.glob("v10.db.before-0011_agent_identity-*.bak")
    assert backup.is_file()
    assert _rows(path, "SELECT content, agent FROM fg_memories") == [("Keep pre-F1 row", None)]
    assert _rows(path, "SELECT name FROM sqlite_master WHERE name = 'fg_board'") == [("fg_board",)]
    assert _rows(path, "SELECT name FROM sqlite_master WHERE name = 'fg_notes'") == [("fg_notes",)]


def test_a_failing_file_changes_nothing(tmp_path, monkeypatch):
    path = tmp_path / "fg.db"
    settings = get_settings()
    migrate_sqlite.apply(str(path), settings)
    nxt = migrate_sqlite.shipped_level() + 1
    _with_level(monkeypatch, tmp_path, f"{nxt:04d}_broken.sql",
                "CREATE TABLE fg_half_done (x integer);\nTHIS IS NOT SQL;\n")
    with pytest.raises(sqlite3.OperationalError):
        migrate_sqlite.apply(str(path), settings)
    assert _rows(path, "SELECT name FROM sqlite_master WHERE name = 'fg_half_done'") == []
    assert _rows(path, "SELECT version FROM fg_migrations ORDER BY version") == [
        ("0010_v2_baseline",), ("0011_agent_identity",), ("0013_board",), ("0014_notes",)]
    assert migrate_sqlite.database_level(str(path), settings) == 14


def test_an_applied_file_that_changed_is_refused(tmp_path):
    path = tmp_path / "fg.db"
    settings = get_settings()
    migrate_sqlite.apply(str(path), settings)
    conn = sqlite3.connect(path)
    conn.execute("UPDATE fg_migrations SET checksum = 'edited'")
    conn.commit()
    conn.close()
    with pytest.raises(RuntimeError, match="checksum drift"):
        migrate_sqlite.apply(str(path), settings)


def test_a_file_a_newer_client_migrated_is_refused_in_strict_mode(tmp_path, monkeypatch):
    path = tmp_path / "fg.db"
    migrate_sqlite.apply(str(path), get_settings())
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA user_version = 99")
    conn.close()
    monkeypatch.setenv("DATABASE_URL", "sqlite:///" + path.as_posix())
    get_settings.cache_clear()
    try:
        assert migrate.schema_levels() == (99, 14)
        with pytest.raises(migrate.SchemaTooNew, match="level 99"):
            migrate.check_schema_compatible(strict=True)
        migrate.check_schema_compatible(strict=False)  # a server only warns
    finally:
        monkeypatch.delenv("DATABASE_URL")
        get_settings.cache_clear()


def test_a_nested_write_keeps_its_transactions_clock(tmp_path):
    path = tmp_path / "fg.db"
    settings = get_settings()
    migrate_sqlite.apply(str(path), settings)
    store = SQLiteStore(settings, str(path))
    with store.write() as outer:
        with store.write() as inner:  # a savepoint: one transaction, one time
            assert inner._now == outer._now
    with store.write() as later:
        assert later._now > outer._now
