"""The command line on a server with accounts: it acts in the operator's own workspace, and
never in somebody else's that happens to use the same project names."""

from __future__ import annotations

import asyncio
import json

import pytest
from typer.testing import CliRunner

from mayinsa import config, identity, migrate, names, post_deploy
from mayinsa.core import accounts, service, workspaces
from mayinsa.db import close_pool, system_cursor
from mayinsa.identity import acting_as
from mayinsa.interfaces import mcp_server
from mayinsa.interfaces.cli import app
from mayinsa.local import binding, hook
from tests.accounts import own_server

pytestmark = pytest.mark.postgres_only

_PASSWORD = "correct horse battery"
runner = CliRunner()


@pytest.fixture(scope="module")
def _people(db):
    """A customer signed up before the operator did, and both use the same names."""
    with own_server() as url:
        migrate.apply_migrations(include_optional=False)
        assert post_deploy.run()["ok"]
        people = {}
        for name, admin in (("customer", False), ("operator", True)):
            user = accounts.create_user(f"{name}@example.test", _PASSWORD, is_admin=admin,
                                        email_verified=True)
            workspaces.provision_workspace(user["id"])
            with acting_as(workspaces.caller(user["id"], actor=f"user:{user['id']}")):
                service.create_project("shop")
                service.create_project(f"{name}-only")
                for project, kind in (("shop", "task"), ("global", "preference")):
                    service.remember(project=project, type=kind, niche=None,
                                     content=f"Something the {name} keeps in {project}.")
            people[name] = user["id"]
        yield url, people


@pytest.fixture()
def people(_people, monkeypatch, tmp_path):
    url, people = _people
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("MAYINSA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.chdir(tmp_path)
    close_pool()
    config.get_settings.cache_clear()
    yield people
    close_pool()
    config.get_settings.cache_clear()


def _run(*args: str, **kwargs):
    done = runner.invoke(app, list(args), **kwargs)
    assert done.exit_code == 0, (done.output, done.exception)
    return done.output


def _said_by(user_id: str) -> list[str]:
    with system_cursor() as cur:
        cur.execute("SELECT m.content FROM fg_memories m JOIN fg_projects p ON p.id = m.project_id "
                    "JOIN fg_workspaces w ON w.id = p.workspace_id "
                    "WHERE w.personal_of = %s AND m.expired_at IS NULL ORDER BY 1", (user_id,))
        return [r["content"] for r in cur.fetchall()]


def test_reading_shows_the_operators_own_and_nothing_of_a_customer(people):
    for command in (("list",), ("list", "shop"), ("search", "global", "Something keeps"),
                    ("projects",), ("context", "shop"), ("get", "#1", "--project", "shop")):
        assert "customer" not in _run(*command), command
    assert "the operator keeps in shop" in _run("list", "shop")


def test_writing_lands_with_the_operator_under_a_name_both_use(people):
    before = _said_by(people["customer"])
    _run("remember", "global", "preference", "Written on the server.")
    _run("update", "#1", "--project", "shop", "--body", "Changed on the server.")
    assert _said_by(people["customer"]) == before
    assert "Written on the server." in _said_by(people["operator"])
    with system_cursor() as cur:
        cur.execute("SELECT DISTINCT p.owner_user_id::text AS who FROM fg_memories m "
                    "JOIN fg_projects p ON p.id = m.project_id "
                    "WHERE m.body = 'Changed on the server.'")
        assert [r["who"] for r in cur.fetchall()] == [people["operator"]]


def test_an_export_holds_the_operators_projects_and_can_be_read_back(people, tmp_path):
    file = tmp_path / "memory.jsonl"
    _run("export", "-o", str(file))
    text = file.read_text(encoding="utf-8")
    assert "the operator keeps in shop" in text and "customer" not in text
    customers = _said_by(people["customer"])
    mine = _said_by(people["operator"])
    _run("import", str(file), "--replace")
    assert _said_by(people["operator"]) == mine
    assert _said_by(people["customer"]) == customers


def test_nothing_is_done_while_nobody_runs_the_server(people):
    with system_cursor() as cur:
        cur.execute("UPDATE fg_users SET is_active = false WHERE id = %s", (people["operator"],))
    try:
        for args in (("list",), ("remember", "global", "preference", "Whose is this?")):
            refused = runner.invoke(app, list(args))
            assert refused.exit_code == 1 and "OPERATOR_USER_ID" in refused.output
        said = json.loads(runner.invoke(app, ["list", "--json"]).output.splitlines()[-1])
        assert said["error"] == "NotFound"
    finally:
        with system_cursor() as cur:
            cur.execute("UPDATE fg_users SET is_active = true WHERE id = %s", (people["operator"],))


def test_an_app_or_a_hook_on_this_machine_is_the_operator_too(people, tmp_path):
    me = identity.Caller(actor=names.LOCAL_ACTOR, client="cli")
    with acting_as(me):
        said = asyncio.run(mcp_server._text(service.list_items, str, "shop"))
    assert "the operator keeps" in said and "customer" not in said
    (tmp_path / names.BINDING_FILE).write_text('project = "shop"\n', encoding="utf-8")
    pack = hook.session_start({"source": "startup", "cwd": str(tmp_path)})
    assert "customer" not in pack and "shop" in pack


def test_a_folder_bound_to_a_customers_project_is_bound_to_nothing(people):
    assert binding.project_exists("operator-only") and not binding.project_exists("customer-only")
