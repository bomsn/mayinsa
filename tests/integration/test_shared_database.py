"""A login of its own in a Postgres that other programs use too (scripts/fg_role.sql)."""

from __future__ import annotations

import shutil
import subprocess
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from mayinsa import config, migrate, post_deploy
from mayinsa.core import accounts, workspaces
from mayinsa.db import close_pool, system_cursor
from mayinsa.identity import acting_as
from mayinsa.store import get_store
from tests.accounts import own_server

pytestmark = pytest.mark.postgres_only

SCRIPT = Path(__file__).parents[2] / "scripts" / "fg_role.sql"


@pytest.fixture
def under_its_own_login(db, monkeypatch):
    """A database with another program's table in it, and this service as the script lets it in."""
    if shutil.which("psql") is None:
        pytest.skip("needs psql")
    password = uuid.uuid4().hex
    with own_server() as url:
        with psycopg.connect(url, autocommit=True) as admin:
            if admin.execute("SELECT 1 FROM pg_roles WHERE rolname = 'mayinsa_app'").fetchone():
                pytest.skip("this server has the login already, with a password nobody here knows")
            admin.execute("CREATE TABLE the_shop (secret text)")
            ran = subprocess.run(["psql", url, "-v", f"fg_password={password}", "-f", str(SCRIPT)],
                                 capture_output=True, text=True, timeout=60)
            try:
                assert ran.returncode == 0, ran.stderr
                monkeypatch.setenv("DATABASE_URL", make_conninfo(
                    **{**conninfo_to_dict(url), "user": "mayinsa_app", "password": password}))
                close_pool()
                config.get_settings.cache_clear()
                yield
            finally:
                close_pool()
                admin.execute("DROP OWNED BY mayinsa_app CASCADE")
                admin.execute("DROP ROLE mayinsa_app")


def test_the_service_runs_under_a_login_that_reaches_nothing_else(under_its_own_login):
    assert migrate.main([]) == 0
    assert post_deploy.run()["ok"]

    emma, noah = (workspaces.caller(accounts.create_user(
        f"{name}@example.com", "correct horse battery", name=name, email_verified=True)["id"])
        for name in ("emma", "noah"))
    with acting_as(emma), get_store().write() as tx:
        tx.insert_project("cakes", "Cakes", None, {})
        assert tx.project("cakes") is not None
    with acting_as(noah), get_store().snapshot() as tx:
        assert tx.project("cakes") is None  # a request still sees one workspace alone

    with pytest.raises(psycopg.errors.InsufficientPrivilege), system_cursor() as cur:
        cur.execute("SELECT * FROM the_shop")
