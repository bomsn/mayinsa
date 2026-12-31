"""An optional install said in words, and only when it really is missing; a store that
fails mid-command said in words, and only when it is the store that failed."""

from __future__ import annotations

import json
import sqlite3
import sys

import pytest
import typer

from mayinsa import extras
from mayinsa.interfaces import cli_run
from mayinsa.names import APP


def test_a_missing_extra_names_itself_and_the_install_that_works():
    with pytest.raises(extras.MissingExtra) as e:
        extras.need("fg_not_installed_anywhere", extras.SERVER, f"{APP} serve")
    assert str(e.value) == (
        f"{APP} serve needs the 'server' extra, which this install doesn't have (no "
        f"fg_not_installed_anywhere): pip install \"{APP}[server]\"")


def test_an_installed_package_that_fails_to_import_is_not_a_missing_extra(tmp_path,
                                                                         monkeypatch):
    """A broken install (a library its own import needs is gone) shows its own error."""
    (tmp_path / "fg_broken_pkg").mkdir()
    (tmp_path / "fg_broken_pkg" / "__init__.py").write_text("import fg_its_missing_dependency\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    with pytest.raises(ModuleNotFoundError, match="fg_its_missing_dependency"):
        extras.need("fg_broken_pkg", extras.POSTGRES, "a Postgres store")
    sys.modules.pop("fg_broken_pkg", None)


def test_only_a_store_that_cant_be_used_is_reworded():
    assert cli_run.store_failure(sqlite3.OperationalError("database is locked"))
    assert not cli_run.store_failure(sqlite3.IntegrityError("UNIQUE constraint failed"))
    assert not cli_run.store_failure(ValueError("a bug elsewhere"))
    psycopg = pytest.importorskip("psycopg")
    assert cli_run.store_failure(psycopg.OperationalError("connection refused"))
    assert not cli_run.store_failure(psycopg.errors.UndefinedColumn("column x does not exist"))


def test_a_store_failure_is_said_as_the_command_speaks(capsys, monkeypatch):
    from mayinsa import config

    monkeypatch.setenv("DATABASE_URL", "postgresql://u:s3cret@db.internal:5432/mem")
    config.get_settings.cache_clear()
    try:
        with pytest.raises(typer.Exit), cli_run.store_errors_said(as_json=True):
            raise sqlite3.OperationalError("database is locked\nsecond line")
        said = json.loads(capsys.readouterr().out)
        assert said == {"error": "OperationalError", "message": "postgres at "
                        "db.internal:5432/mem (DATABASE_URL from the process environment) "
                        "can't be used (database is locked)"}
        with pytest.raises(typer.Exit), cli_run.store_errors_said():
            raise sqlite3.OperationalError("auth failed for s3cret")
        assert "can't be used (auth failed for ***)" in capsys.readouterr().err
        with pytest.raises(sqlite3.IntegrityError), cli_run.store_errors_said():
            raise sqlite3.IntegrityError("a bug keeps its traceback")
    finally:
        config.get_settings.cache_clear()
