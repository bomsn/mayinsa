"""Accounts in tests: a server of one's own, and an administrator on the shared one."""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Iterator
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from psycopg import sql

from mayinsa import config
from mayinsa.core import accounts
from mayinsa.db import close_pool, system_cursor, system_tx
from tests.conftest import _TEST_DB

TOKEN = "own-server-static-token-0123456789"


@contextlib.contextmanager
def own_server(**settings: str) -> Iterator[str]:
    """An empty database of its own, as a public server's settings reach it. Nothing is
    migrated yet; the database is dropped afterwards."""
    # Not DATABASE_URL: a module's fixture runs before its first test leaves the store that the
    # module before it was on.
    parts = urlsplit(_TEST_DB)
    name = f"mayinsa_own_{uuid.uuid4().hex[:10]}_test"
    url = urlunsplit(parts._replace(path=f"/{name}"))
    with psycopg.connect(urlunsplit(parts._replace(path="/postgres")), autocommit=True) as server:
        server.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            with pytest.MonkeyPatch.context() as env:
                for key, value in {"DATABASE_URL": url, "DOMAIN": "localhost", "API_TOKEN": TOKEN,
                                   "JWT_SECRET": "own-server-jwt-secret-0123456789",
                                   "OAUTH_ENABLED": "true", "OPEN_SIGNUP": "true", **settings}.items():
                    env.setenv(key, value)
                close_pool()
                config.get_settings.cache_clear()
                yield url
        finally:
            close_pool()
            config.get_settings.cache_clear()
            server.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def hand_over(slug: str, user_id: str) -> None:
    """A project made without a caller becomes this person's."""
    with system_tx() as cur:
        cur.execute("UPDATE fg_projects p SET owner_user_id = w.personal_of, workspace_id = w.id "
                    "FROM fg_workspaces w WHERE w.personal_of = %s AND p.slug = %s", (user_id, slug))
        assert cur.rowcount == 1, f"{cur.rowcount} projects are called {slug}"


@contextlib.contextmanager
def first_admin(email: str, password: str, **about) -> Iterator[dict]:
    with system_cursor() as cur:
        cur.execute("SELECT id FROM fg_projects WHERE owner_user_id IS NULL")
        the_servers_own = [r["id"] for r in cur.fetchall()]
    # The first administrator takes over what a server without accounts held: the projects every
    # other test on this database uses. They go back afterwards.
    user = accounts.create_user(email, password, is_admin=True, **about)
    try:
        yield user
    finally:
        with system_tx() as cur:
            cur.execute("UPDATE fg_projects SET owner_user_id = NULL, "
                        "workspace_id = fg_servers_own_workspace() "
                        "WHERE id = ANY(%s) AND owner_user_id = %s", (the_servers_own, user["id"]))
            cur.execute("DELETE FROM fg_users WHERE id = %s", (user["id"],))
