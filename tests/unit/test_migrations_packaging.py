"""Migrations ship inside the package (a pip/uvx install must migrate from any cwd),
and the post-deploy contract is enforced at discovery. No database needed."""

from __future__ import annotations

import importlib
import re
import sys
from pathlib import Path

import pytest

from mayinsa import migrate, migrate_sqlite
from mayinsa.migrations.post_deploy import dialects, discover


def test_schema_sql_resolves_from_the_package_not_the_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # no migrations/ here
    names = [f.name for f in migrate._schema_files()]
    assert names[0] == migrate_sqlite.schema_files()[0].name == "0001_schema.sql"
    assert names == sorted(names)


def test_levels_compare_numerically():
    assert migrate_sqlite.level("0009_y") == 9
    assert migrate_sqlite.level("0010_x") > migrate_sqlite.level("0009_y")
    assert migrate_sqlite.level("notes") == -1


def _package(tmp_path: Path, name: str, files: dict[str, str]) -> str:
    pkg = tmp_path / name
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    for fname, body in files.items():
        (pkg / fname).write_text(body)
    # the import system caches each directory's listing: a package made moments after an
    # earlier import from the same directory is otherwise missed now and then
    importlib.invalidate_caches()
    return name


_OK = "ID = {id!r}\nTITLE = 't'\ndef precondition(ctx): return None\n" \
      "def forward(ctx): return ''\ndef verify(ctx): return None\n"


def test_discover_orders_by_name_and_skips_helpers(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path))
    name = _package(tmp_path, "pd_order", {
        "m2026_10_05_b.py": _OK.format(id="b"),
        "m2026_10_04_a.py": _OK.format(id="a"),
        "helpers.py": "X = 1\n",
    })
    assert [m.ID for m in discover(name)] == ["a", "b"]
    sys.modules.pop(name, None)


def test_discover_rejects_incomplete_or_duplicate_modules(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path))
    incomplete = _package(tmp_path, "pd_incomplete", {"m1.py": "ID = 'x'\nTITLE = 't'\n"})
    with pytest.raises(ImportError, match="missing"):
        discover(incomplete)
    dupes = _package(tmp_path, "pd_dupes", {"m1.py": _OK.format(id="same"),
                                            "m2.py": _OK.format(id="same")})
    with pytest.raises(ImportError, match="duplicate"):
        discover(dupes)
    for i, bad in enumerate(("('postgres', 'oracle')", "'postgres'", "()")):
        name = _package(tmp_path, f"pd_dialect{i}",
                        {"m1.py": _OK.format(id="x") + f"DIALECTS = {bad}\n"})
        with pytest.raises(ImportError, match="DIALECTS must be a non-empty tuple"):
            discover(name)


def test_every_data_step_reaches_every_store():
    """A data step written for Postgres alone would leave SQLite stores behind."""
    for step in discover():
        assert set(dialects(step)) == {"postgres", "sqlite"}, (
            f"{step.ID} runs on {dialects(step)}: declare DIALECTS = ('postgres', 'sqlite') and "
            "branch on ctx.dialect")


# What the build before this one may still be using while a deploy runs, and needs again
# after a rollback. A column made NOT NULL is not covered: only its migration's own text
# says whether a trigger fills it for that build.
_TAKES_AWAY = re.compile(
    r"\bDROP\s+(?!POLICY\b)\w+|\bRENAME\b|\bTRUNCATE\b|\bDELETE\s+FROM\b"
    r"|\bALTER\s+(?:COLUMN\s+)?\w+\s+(?:SET\s+DATA\s+)?TYPE\b", re.I)


def takes_away(sql: str) -> list[str]:
    sql = re.sub(r"--[^\n]*|/\*.*?\*/", " ", sql, flags=re.S)
    return [" ".join(m.group().split()) for m in _TAKES_AWAY.finditer(sql)]


@pytest.mark.parametrize("sql", [
    "ALTER TABLE fg_links DROP COLUMN body;", "alter table fg_links\n  drop constraint x;",
    "DROP TABLE IF EXISTS fg_links;", "ALTER TABLE a RENAME COLUMN b TO c;", "TRUNCATE fg_links;",
    "DO $$ BEGIN DELETE FROM fg_links; END $$;", "ALTER TABLE a ALTER COLUMN b TYPE text;",
    "ALTER TABLE a ALTER b SET DATA TYPE text;", "DROP INDEX fg_x;"])
def test_a_schema_file_that_takes_something_away_is_noticed(sql):
    assert takes_away(sql)


@pytest.mark.parametrize("sql", [
    "-- never DROP TABLE here\nALTER TABLE a ADD COLUMN b text;", "/* RENAME */ SELECT 1;",
    "DROP POLICY IF EXISTS p ON fg_links;", "CREATE TRIGGER t BEFORE DELETE ON a EXECUTE FUNCTION f();",
    "a uuid REFERENCES b(id) ON DELETE CASCADE", "CREATE TYPE mood AS ENUM ('ok');"])
def test_a_schema_file_that_only_adds_passes(sql):
    assert not takes_away(sql)


def test_the_schema_stage_only_adds():
    """The build before this one serves during a deploy and again after a rollback: what it
    reads must still be there. Removing is a post-deploy step (docs/ops/upgrades.md)."""
    files = [*migrate._schema_files(), *migrate_sqlite.schema_files()]
    found = {f"{f.parent.name}/{f.name}": gone for f in files if (gone := takes_away(f.read_text("utf-8")))}
    # the triggers that keep a file's search index
    assert found == {"sqlite/0001_schema.sql": ["DELETE FROM", "DELETE FROM"]}
