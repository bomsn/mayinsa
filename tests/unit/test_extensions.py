"""Finding installed extensions, and refusing to run without one a server was meant to have."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from mayinsa import config, extensions, identity, migrate
from mayinsa.core import faults, limits
from mayinsa.core.limits import Limits
from mayinsa.interfaces import with_more


class _EntryPoint:
    value = "somewhere:Something"

    def __init__(self, name: str, target: Any) -> None:
        self.name = name
        self._target = target

    def load(self) -> Any:
        if isinstance(self._target, Exception):
            raise self._target
        return self._target


class _Extension(extensions.Extension):
    name = "example"


class _Other(extensions.Extension):
    name = "other"

    def limits(self, workspace_id: str, cur: Any) -> Any:
        return Limits(projects=1, memories=2, apps=3)


class _MadeForAnotherVersion:
    name = "old"


def _breaks() -> None:
    raise ValueError("no key")


@pytest.fixture()
def load(monkeypatch):
    def call(*installed: _EntryPoint, **env: str) -> tuple[extensions.Extension, ...]:
        monkeypatch.setattr(extensions.metadata, "entry_points", lambda group: installed)
        monkeypatch.setattr(extensions, "_installed", ())  # as it is again after the test
        for key, value in {"DATABASE_URL": "postgresql://localhost/x", "HOSTED": "",
                           **env}.items():
            monkeypatch.setenv(key, value)
        return extensions.load(config.load_settings())

    return call


def test_your_own_copy_needs_none(load):
    assert load() == ()


def test_installed_ones_are_loaded_in_one_order_on_every_machine(load):
    found = load(_EntryPoint("b", _Extension), _EntryPoint("a", _Other), HOSTED="true")
    assert [each.name for each in found] == ["other", "example"]
    assert extensions.installed() == found


def test_the_first_with_an_answer_says_what_a_workspace_may_hold(load):
    load(_EntryPoint("a", _Extension), _EntryPoint("b", _Other))
    assert limits.of("w") == Limits(projects=1, memories=2, apps=3)


def test_the_settings_say_it_when_none_has_an_answer(load, monkeypatch):
    monkeypatch.setattr(limits, "get_settings", config.load_settings)
    load(_EntryPoint("a", _Extension), QUOTA_MAX_PROJECTS="7")
    assert limits.of("w").projects == 7


@pytest.mark.parametrize("target, said", [
    (ImportError("no module named x"), "ImportError: no module named x"),
    (_breaks, "ValueError: no key"),
    (_MadeForAnotherVersion, "made for another version"),
])
@pytest.mark.parametrize("hosted", ["", "true"])
def test_one_that_does_not_load_stops_the_server(load, target, said, hosted):
    with pytest.raises(extensions.ExtensionError, match=said):
        load(_EntryPoint("good", _Extension), _EntryPoint("bad", target), HOSTED=hosted)


@pytest.mark.parametrize("installed", [(), (_EntryPoint("a", _Extension),)])
def test_a_hosted_server_refuses_a_local_file(load, installed):
    with pytest.raises(extensions.ExtensionError, match="needs Postgres"):
        load(*installed, HOSTED="true", DATABASE_URL="sqlite:///memory.db")


def test_a_hosted_server_refuses_to_run_without_one(load):
    with pytest.raises(extensions.ExtensionError, match="no extension is installed"):
        load(HOSTED="true")


class _WithNews(_Extension):
    def after_answer(self, project: str, tool: str) -> Iterator[str]:
        yield f"a rule of {project} changed"
        raise OSError("the rest can't be read")


def test_news_already_given_arrives_when_the_next_piece_fails(load, monkeypatch):
    failed = []
    monkeypatch.setattr(faults, "report", lambda fault, error: failed.append(fault))
    load(_EntryPoint("a", _WithNews), _EntryPoint("b", _Extension))
    with identity.acting_as(identity.Caller(client="claude-code")):
        assert with_more.for_the_app("bakery", "list") == ["a rule of bakery changed"]
    assert failed == [faults.Fault.GIVEN]


class _WithTables(_Extension):
    def __init__(self, *names: str) -> None:
        self.names = names

    def schema_files(self, dialect: str) -> list[Any]:
        return [Path(name) for name in self.names]


def test_the_files_of_every_extension_come_in_order():
    found = migrate.extension_files([_WithTables("b_0002.sql", "b_0001.sql"), _Extension(),
                                     _WithTables("a_0001.sql")])
    assert [file.name for file in found] == ["b_0001.sql", "b_0002.sql", "a_0001.sql"]


def test_an_extension_cannot_pass_a_file_off_as_one_of_ours():
    """Its number would count as this package's level, and a build without it would think
    itself out of date."""
    with pytest.raises(extensions.ExtensionError, match="0030_more.sql"):
        migrate.extension_files([_WithTables("0030_more.sql")])
