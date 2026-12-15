"""Migrations ship inside the package (a pip/uvx install must migrate from any cwd),
and the post-deploy contract is enforced at discovery. No database needed."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

from mayinsa import migrate
from mayinsa.migrations.post_deploy import discover


def test_schema_sql_resolves_from_the_package_not_the_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # no migrations/ here
    monkeypatch.delenv(migrate.MIGRATIONS_DIR_ENV, raising=False)
    names = [f.name for f in migrate._schema_files()]
    assert names[0] == "0001_init.sql" and "0009_deploy_migrations.sql" in names
    assert names == sorted(names)


def test_levels_compare_numerically():
    assert migrate._level("0009_deploy_migrations") == 9
    assert migrate._level("0010_x") > migrate._level("0009_y")
    assert migrate._level("notes") == -1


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
    """A data step written for Postgres alone would leave SQLite stores behind. The steps
    from before the SQLite store are settled by its baseline; every other one must
    declare that it runs on both stores."""
    from mayinsa.migrate_sqlite import SETTLED_BY_BASELINE
    from mayinsa.migrations.post_deploy import dialects

    shipped = {m.ID: dialects(m) for m in discover()}
    assert set(SETTLED_BY_BASELINE) <= set(shipped)  # no stale name in the settled list
    for mid, stores in shipped.items():
        assert "postgres" in stores, mid  # production runs Postgres
        assert mid in SETTLED_BY_BASELINE or "sqlite" in stores, (
            f"{mid} runs on {stores}: declare DIALECTS = ('postgres', 'sqlite') and branch "
            "on ctx.dialect")
