"""Shared test setup: point the service at a throwaway test database and reset caches.

Unit tests need no database. Integration and scenario tests use the `db` fixture, once
per store: on Postgres it SKIPS cleanly when no server is reachable, and on SQLite it
uses a fresh file, so `pytest` is green with just the base deps installed and no server.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

import pytest

# Default to a dedicated `_test` database on the docker-compose server; override with
# TEST_DATABASE_URL. The integration `db` fixture creates it when missing. 127.0.0.1,
# not localhost: on Windows `localhost` tries ::1 first, and with Docker publishing on
# IPv4 only every new connection stalls ~5s before falling back.
_TEST_DB = os.environ.get(
    "TEST_DATABASE_URL", "postgresql://mayinsa:mayinsa@127.0.0.1:5433/mayinsa_test"
)

# Integration tests create and delete rows (including in the shared `global` project).
# Pointed at a real database they destroy real memories, so anything not named *_test
# is refused outright rather than trusted.
if not urlsplit(_TEST_DB).path.lstrip("/").endswith("_test"):
    raise pytest.UsageError(
        f"refusing to run tests against {urlsplit(_TEST_DB).path.lstrip('/')!r}: "
        "TEST_DATABASE_URL must name a database ending in '_test'"
    )


# Every test that uses the database runs once per store: the service behaves the same on
# Postgres and on a local SQLite file, so its tests are the conformance suite. A module
# testing a Postgres-only feature (accounts, OAuth, the browser pages, Postgres migrations)
# says so with `pytestmark = pytest.mark.postgres_only` and runs once, on Postgres.
STORES = ("postgres", "sqlite")


@dataclass(frozen=True)
class StoreTarget:
    name: str
    url: str


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "postgres_only: tests a Postgres-only feature; runs on Postgres alone")
    config.addinivalue_line(
        "markers", "sqlite_only: the SQLite twin of a postgres_only test (a mechanism only "
                   "SQLite has, e.g. its single write lock); runs on SQLite alone")
    config.addinivalue_line(
        "markers", "windows_only: a behaviour only Windows has; not collected elsewhere")
    config.addinivalue_line(
        "markers", "posix_only: a behaviour Windows does not have; not collected there")


def pytest_collection_modifyitems(config, items):
    other = "posix_only" if os.name == "nt" else "windows_only"
    elsewhere = [item for item in items if item.get_closest_marker(other)]
    if elsewhere:
        config.hook.pytest_deselected(items=elsewhere)
        items[:] = [item for item in items if item not in elsewhere]


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """With TEST_NO_SKIPS set, a skipped test fails the run. Without it a database that is
    not there quietly takes half the suite with it, and the run still looks green."""
    report = (yield).get_result()
    if os.environ.get("TEST_NO_SKIPS") and report.skipped:
        report.longrepr = f"skipped, and TEST_NO_SKIPS is set: {report.longrepr}"
        report.outcome = "failed"


_STORE_URLS: dict[str, str] = {}  # the store each parameter of ``db`` stands for, once it is there


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    """The store a test is about, before any of its fixtures: a module's server is built ahead
    of the function-scoped ``_active_store``, and was built on the store of the test before it."""
    params = getattr(getattr(item, "callspec", None), "params", {})
    url = _STORE_URLS.get(params.get("db", "postgres"), _TEST_DB)
    if "db" in getattr(item, "fixturenames", ()):
        _activate(url)


def pytest_generate_tests(metafunc):
    if "db" not in metafunc.fixturenames:
        return
    if metafunc.definition.get_closest_marker("sqlite_only"):
        metafunc.parametrize("db", ["sqlite"], indirect=True, scope="session")
    elif not metafunc.definition.get_closest_marker("postgres_only"):
        metafunc.parametrize("db", STORES, indirect=True, scope="session")


@pytest.fixture(scope="session", autouse=True)
def _test_env(tmp_path_factory):
    from mayinsa import names

    # local mode: never the developer's own data dir, binding or pinned project
    os.environ[names.DATA_DIR_ENV] = str(tmp_path_factory.mktemp("data-dir"))
    for key in (names.PROJECT_ENV, "CLAUDE_PROJECT_DIR"):
        os.environ.pop(key, None)
    _point_at(_TEST_DB)
    # a server process never reads the repository's own .env
    os.environ["ENV_FILE"] = os.path.join(os.getcwd(), "does-not-exist.env")
    os.environ["EMBEDDINGS"] = "off"
    os.environ["RELEVANCE_BACKEND"] = "pg_text"
    os.environ.pop("API_TOKEN", None)
    # nor the developer's agent clients: doctor reads their configs for install's entries
    clients = tmp_path_factory.mktemp("clients")
    os.environ["CLAUDE_CONFIG_DIR"] = str(clients / "claude")
    os.environ["CODEX_HOME"] = str(clients / "codex")
    _reset_caches()
    yield


def _point_at(url: str) -> None:
    """The store under test, where each kind of process reads it: a server process from
    DATABASE_URL in its environment, a local client (a CLI command run in this process)
    from its data folder's config.env, which wins over the environment. A test that
    wants a local client to take the environment's store gives it another data folder."""
    from pathlib import Path

    from mayinsa import names

    os.environ["DATABASE_URL"] = url
    data = os.environ.get(names.DATA_DIR_ENV)
    if data:
        Path(data, names.CONFIG_FILE).write_text(f"DATABASE_URL={url}\n", encoding="utf-8")


def _reset_caches() -> None:
    from mayinsa import config, db, ratelimit
    from mayinsa.store import sqlite

    config.get_settings.cache_clear()
    db.close_pool()
    sqlite.close_connections()
    ratelimit._client.cache_clear()


def _activate(url: str) -> None:
    """Point the service at ``url`` (only a change resets the cached settings and
    connections)."""
    if os.environ.get("DATABASE_URL") != url:
        _point_at(url)
        _reset_caches()


@pytest.fixture(scope="session", autouse=True)
def the_engine_alone():
    """These tests are about this package as a copy of one's own runs it. An extension
    installed beside it has tests of its own, which let it back in."""
    from mayinsa import extensions

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(extensions, "ENTRY_POINT_GROUP", "nothing.installed")
        yield


@pytest.fixture(autouse=True)
def _server_mode():
    """A CLI command enters local mode for its process (config.enter_local_mode); a test
    process runs many, so each test starts and ends as a server process."""
    from mayinsa import config
    from mayinsa.interfaces import cli_run

    yield
    if config._local_mode:
        config._local_mode = False
        config.get_settings.cache_clear()
    cli_run.begin()


@pytest.fixture(autouse=True)
def _active_store(request):
    """Each test talks to the store it was parametrized with; a test without the
    database keeps the Postgres URL (its default)."""
    if "db" in request.fixturenames:
        _activate(request.getfixturevalue("db").url)
    else:
        _activate(_TEST_DB)


def _ensure_database(url: str) -> None:
    """Use the (already *_test-guarded) test database, creating it on first use.

    The target is tried first, so a role that may use the test database but not the
    `postgres` maintenance DB still runs the suite. Only when the target is unreachable
    does the maintenance DB decide: create it if missing, else re-raise the original
    error (a connect failure carries no SQLSTATE to tell "missing" from "down").
    CREATE DATABASE can't run inside a transaction, hence autocommit.
    """
    import psycopg
    from psycopg import sql

    try:
        with psycopg.connect(url, connect_timeout=2):
            return
    except psycopg.OperationalError as unreachable:
        name = urlsplit(url).path.lstrip("/")
        admin = urlunsplit(urlsplit(url)._replace(path="/postgres"))
        try:
            conn = psycopg.connect(admin, connect_timeout=2, autocommit=True)
        except psycopg.OperationalError:
            raise unreachable from None
        with conn:
            if conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone():
                raise unreachable
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))


@pytest.fixture(scope="session")
def db(request, tmp_path_factory):
    """A migrated test database on the store the test is parametrized with: the Postgres
    test database (skipping when none is reachable), or a fresh SQLite file."""
    from mayinsa import post_deploy
    from mayinsa.migrate import apply_migrations

    name = getattr(request, "param", "postgres")
    if name == "postgres":
        url = _TEST_DB
        try:
            _ensure_database(url)
        except Exception as e:  # noqa: BLE001 - any connection failure => skip
            pytest.skip(f"no test Postgres reachable ({e}); skipping integration tests")
    else:
        url = "sqlite:///" + (tmp_path_factory.mktemp("store") / "fg_test.db").as_posix()
    _STORE_URLS[name] = url
    _activate(url)
    apply_migrations(include_optional=False)
    settled = post_deploy.run()  # a store as a finished deploy leaves it
    assert settled["ok"], settled
    yield StoreTarget(name, url)
