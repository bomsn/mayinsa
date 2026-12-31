"""A running local client refuses a file another client upgraded past its schema.

Local clients share one SQLite file and upgrade one at a time. A start already refuses a
newer file; a session that was running when another client migrated it must refuse too,
on its next read or write, in words, with nothing written.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager

import pytest

from mayinsa.config import get_settings
from mayinsa.core import service
from mayinsa.core.errors import SchemaTooNew
from mayinsa.migrate_sqlite import shipped_level
from mayinsa.store import get_store, sqlite_path
from tests.sql import fetch_one

pytestmark = pytest.mark.sqlite_only


@contextmanager
def _upgraded_elsewhere():
    """Another client's migration: the file's level moves past this build's, then back."""
    other = sqlite3.connect(sqlite_path(get_settings().database_url), isolation_level=None)
    other.execute(f"PRAGMA user_version = {shipped_level() + 1}")
    try:
        yield
    finally:
        other.execute(f"PRAGMA user_version = {shipped_level()}")
        other.close()


def _count(project: str) -> int:
    return fetch_one("SELECT count(*) AS n FROM fg_memories m JOIN fg_projects p "
                     "ON p.id = m.project_id WHERE p.slug = %s", (project,))["n"]


def test_a_running_client_neither_writes_nor_reads_a_newer_file(project):
    service.remember(project=project, niche=None, type="idea", content="Ship the weekly digest")
    before = _count(project)
    with _upgraded_elsewhere():
        for call in (
            lambda: service.remember(project=project, niche=None, type="idea",
                                     content="Try annual pricing for teams"),
            lambda: service.update("#1", project=project, status="done"),
            lambda: service.list_items(project),
            lambda: service.context(project),
            lambda: service.search(project, "digest"),
        ):
            with pytest.raises(SchemaTooNew, match=f"schema level {shipped_level() + 1}.*"
                                                   "Upgrade this client"):
                call()
        with pytest.raises(SchemaTooNew), get_store().snapshot():  # an export's read
            pass
    assert _count(project) == before
    assert service.list_items(project).total == 1  # the level back: served again


def test_a_batch_names_the_refusal_on_each_entry(project):
    with _upgraded_elsewhere():
        results = service.remember_many(project, [
            {"type": "idea", "content": "Offer a referral credit"},
            {"type": "idea", "content": "Publish the changelog as RSS"}])
    assert [r.status.value for r in results] == ["rejected", "rejected"]
    assert all("Upgrade this client" in r.reason for r in results)
    assert _count(project) == 0
