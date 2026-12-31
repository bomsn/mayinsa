"""A workspace for every account: what it keeps apart, and who it lets in."""

from __future__ import annotations

import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from starlette.testclient import TestClient

from mayinsa import config, identity, migrate, post_deploy
from mayinsa.core import accounts, agent_keys, oauth_state, service, tool_calls, workspaces
from mayinsa.core.errors import InvalidInput
from mayinsa.db import cursor, system_cursor, system_tx, tx
from mayinsa.interfaces import oauth
from tests import apart
from tests.accounts import TOKEN, own_server

pytestmark = pytest.mark.postgres_only

_PASSWORD = apart.PASSWORD
_MCP = {"Accept": "application/json, text/event-stream"}


@pytest.fixture(scope="module")
def _two_accounts(db):
    with apart.two_accounts() as both:
        yield both


@pytest.fixture()
def server(_two_accounts):
    url, people = _two_accounts
    with apart.served(url):
        yield people


def test_no_route_shows_or_changes_another_account(server):
    routes, answered = apart.ask_every_route(server)
    assert routes >= 45 and answered > 60, (routes, answered)  # it did ask


def test_no_tool_shows_or_changes_another_account(server):
    assert apart.ask_every_tool(server) == 7


def test_a_moved_project_takes_everything_in_it_along(server):
    apart.moves_whole(server, apart.TABLES)


def test_a_request_reaches_no_table_that_is_not_locked(server):
    """Requests run as ``mayinsa_rls``. A table it may use is locked to a workspace, or
    holds nothing of anybody's; a new table is neither until its migration says so."""
    with system_tx() as cur:
        assert not _unlocked(cur)
        cur.execute("CREATE TABLE fg_new (project_id uuid)")
        assert not _unlocked(cur)  # nobody granted it: a request can't reach it
        cur.execute("GRANT SELECT ON fg_new TO mayinsa_rls")
        assert _unlocked(cur) == {"fg_new": ["SELECT"]}
        cur.execute("ALTER TABLE fg_new ENABLE ROW LEVEL SECURITY; ALTER TABLE fg_new FORCE ROW LEVEL "
                    "SECURITY; CREATE POLICY everyone ON fg_new USING (true)")
        assert _unlocked(cur) == {"fg_new": ["SELECT"]}  # locked in name only
        cur.execute("DROP TABLE fg_new")


def _unlocked(cur) -> dict[str, list[str]]:
    cur.execute("""
        SELECT c.relname AS name, array_agg(may ORDER BY may) AS may FROM pg_class c,
               unnest(ARRAY['DELETE', 'INSERT', 'SELECT', 'TRUNCATE', 'UPDATE']) may
        WHERE c.relkind IN ('r', 'p', 'v', 'm') AND c.relname LIKE 'fg\\_%'
          AND has_table_privilege('mayinsa_rls', c.oid, may)
          AND NOT (c.relrowsecurity AND c.relforcerowsecurity
                   AND EXISTS (SELECT 1 FROM pg_policy WHERE polrelid = c.oid)
                   AND NOT EXISTS (SELECT 1 FROM pg_policy p WHERE p.polrelid = c.oid AND p.polpermissive
                                   AND pg_get_expr(p.polqual, p.polrelid) !~ 'fg_reachable_|fg_memories'))
        GROUP BY c.relname""")
    found = {r["name"]: r["may"] for r in cur.fetchall()}
    # which data steps ran, and an audit trail a request can add to and never read
    known = {"fg_deploy_migrations": ["SELECT"], "fg_audit_log": ["INSERT"]}
    return {name: may for name, may in found.items() if known.get(name) != may}


@pytest.mark.parametrize("missing", ["user_id", "workspace_id"])
def test_half_a_caller_is_refused_and_never_unscoped(server, missing):
    whole = {"user_id": str(uuid.uuid4()), "workspace_id": str(uuid.uuid4())}
    with identity.acting_as(identity.Caller(**{**whole, missing: None})):
        for scope in (tx, cursor):
            with pytest.raises(InvalidInput, match="valid person and a valid workspace"), scope():
                pass


def test_a_workspace_nobody_has_and_a_request_that_names_nobody_reach_nothing(server):
    with system_cursor() as cur:
        cur.execute("SELECT count(*) AS n FROM fg_projects")
        assert cur.fetchone()["n"] > 3  # the server's own work reaches everything
    apart.shows_nobody(server, ("fg_projects", "fg_agent_keys", *apart.TABLES))


def test_leaving_a_workspace_ends_what_was_connected_to_it(server):
    bob = server["bob"]
    token, _ = oauth.mint_access_token(bob["client"], bob["id"])
    assert oauth.bearer_caller(token) and oauth.bearer_caller(bob["key"]["key"])
    with system_tx() as cur:
        cur.execute("DELETE FROM fg_workspace_members WHERE user_id = %s RETURNING *", (bob["id"],))
        was = cur.fetchone()
    try:
        assert oauth.bearer_caller(token) is None
        assert oauth.bearer_caller(bob["key"]["key"]) is None
    finally:
        with system_tx() as cur:
            cur.execute("INSERT INTO fg_workspace_members (workspace_id, user_id, role, joined_at) "
                        "VALUES (%(workspace_id)s, %(user_id)s, %(role)s, %(joined_at)s)", was)


def test_a_request_that_names_a_person_and_no_workspace_reaches_nothing(server):
    with system_tx() as cur:
        cur.execute("SELECT set_config('app.user_id', %s, true)", (server["alice"]["id"],))
        cur.execute("SET LOCAL ROLE mayinsa_rls")
        for table in ("fg_projects", *apart.TABLES):
            cur.execute(f"SELECT count(*) AS n FROM {table}")
            assert cur.fetchone()["n"] == 0, table


def test_a_project_is_found_through_its_index_however_many_there_are(server):
    """A row rule the planner can't use reads every account's projects on every request."""
    alice = server["alice"]
    with identity.acting_as(workspaces.caller(alice["id"])), cursor() as cur:
        cur.execute("SET LOCAL enable_seqscan = off")
        for query in ("SELECT * FROM fg_projects WHERE slug = 'shop'", "SELECT * FROM fg_projects"):
            cur.execute(f"EXPLAIN {query}")
            plan = "\n".join(r["QUERY PLAN"] for r in cur.fetchall())
            assert re.search(r"Index Cond: .*workspace_id = ANY", plan), plan


def test_a_write_names_the_account_behind_it(server):
    apart.names_who_wrote(server, ("fg_memories",))


# ---------------------------------------------------------------- connected apps


@pytest.fixture()
def carol(server):
    user = accounts.create_user(f"carol-{uuid.uuid4().hex[:8]}@example.test", _PASSWORD,
                                email_verified=True)
    config.get_settings.cache_clear()
    with pytest.MonkeyPatch.context() as env:
        env.setenv("QUOTA_MAX_AGENT_KEYS", "3")
        config.get_settings.cache_clear()
        yield user
    config.get_settings.cache_clear()


def _lapse(user_id: str, client_id: str) -> None:
    with system_tx() as cur:
        cur.execute("UPDATE fg_oauth_approvals SET created_at = now() - interval '1 day' "
                    "WHERE user_id = %s AND client_id = %s", (user_id, client_id))


def test_the_limit_counts_keys_and_signed_in_apps_together(carol):
    with identity.acting_as(workspaces.caller(carol["id"])):
        key = agent_keys.create_key("one")
        oauth_state.approve(carol["id"], "app-1")
        oauth_state.approve(carol["id"], "app-2")
        with pytest.raises(InvalidInput, match="3 apps are connected"):
            oauth_state.approve(carol["id"], "app-3")
        with pytest.raises(InvalidInput, match="3 apps are connected"):
            agent_keys.create_key("two")
        assert oauth_state.approved(carol["id"], "app-3") is None
        oauth_state.approve(carol["id"], "app-2")  # connected already: keeps its place
        assert workspaces.usage(workspaces.personal_id(carol["id"]))["apps"] == 3

        # one that can no longer act gives its place up, and needs a new one to come back
        _lapse(carol["id"], "app-1")
        assert workspaces.usage(workspaces.personal_id(carol["id"]))["apps"] == 2
        agent_keys.create_key("two")
        with pytest.raises(InvalidInput, match="3 apps are connected"):
            oauth_state.approve(carol["id"], "app-1")
        agent_keys.revoke_key(key["id"])
        oauth_state.approve(carol["id"], "app-1")
        assert workspaces.usage(workspaces.personal_id(carol["id"]))["apps"] == 3

        # one that can still renew itself holds its place however long ago it connected
        oauth._mint_refresh("app-1", carol["id"], "mcp")
        _lapse(carol["id"], "app-1")
        assert workspaces.usage(workspaces.personal_id(carol["id"]))["apps"] == 3


def test_one_app_takes_one_place_however_often_it_is_connected(carol):
    """Codex makes itself known anew at every sign-in. Connecting it again after it was lost, or
    on a second computer, must not use up the plan."""
    def signs_in(client_id: str, name: str) -> None:
        oauth_state.Store("client")[client_id] = {"client_id": client_id, "client_name": name}
        oauth_state.approve(carol["id"], client_id)

    workspace_id = workspaces.personal_id(carol["id"])
    with identity.acting_as(workspaces.caller(carol["id"])):
        agent_keys.create_key("codex-laptop")
        for n in range(4):
            signs_in(f"codex-{n}-{carol['id']}", "Codex")
        assert workspaces.usage(workspace_id)["apps"] == 1
        signs_in(f"claude-{carol['id']}", "Claude")
        signs_in(f"code-{carol['id']}", "Claude Code (work)")  # another one, by the same maker
        assert workspaces.usage(workspace_id)["apps"] == 3
        signs_in(f"codex-5-{carol['id']}", "Codex")  # full, and it is here already
        with pytest.raises(InvalidInput, match="3 apps are connected"):
            signs_in(f"grok-{carol['id']}", "Grok")
        with pytest.MonkeyPatch.context() as env:
            env.setattr(workspaces, "_MAX_APPS", 8)
            with pytest.raises(InvalidInput):  # and there is an end to it
                signs_in(f"codex-6-{carol['id']}", "Codex")


def test_two_apps_at_once_never_both_take_the_last_place(carol):
    def connect(n: int) -> bool:
        try:
            if n % 2:
                oauth_state.approve(carol["id"], f"race-{n}")
            else:
                with identity.acting_as(workspaces.caller(carol["id"])):
                    agent_keys.create_key(f"race-{n}")
            return True
        except InvalidInput:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(connect, range(8))) == 3


def test_a_full_account_is_told_what_to_do_when_an_app_connects(carol):
    from mayinsa.interfaces.http_api import create_app

    for n in range(3):
        oauth_state.approve(carol["id"], f"app-{n}")
    with TestClient(create_app()) as client:
        made = client.post("/register", json={
            "client_name": "One more", "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"]}).json()
        page = client.get("/authorize", params={
            "client_id": made["client_id"], "redirect_uri": made["redirect_uris"][0],
            "response_type": "code", "code_challenge": "x" * 43, "code_challenge_method": "S256",
            "state": "s"})
        rid = re.search(r'name="?rid"? value="([^"]+)"', page.text).group(1)
        reply = client.post("/oauth/login", follow_redirects=False,
                            data={"rid": rid, "email": carol["email"], "password": _PASSWORD})
        assert reply.status_code == 409, reply.text
        assert "3 apps are connected" in reply.text and 'href="/app"' in reply.text
        assert oauth_state.approved(carol["id"], made["client_id"]) is None


# ------------------------------------------------------- a server that ran without accounts


def test_the_first_administrator_takes_over_what_the_token_saved(db):
    with own_server():
        migrate.apply_migrations(include_optional=False)
        assert post_deploy.run()["ok"]

        def seen():
            with identity.acting_as(oauth.bearer_caller(TOKEN)):
                return {p["slug"] for p in service.list_projects()}

        with identity.acting_as(oauth.bearer_caller(TOKEN)):
            service.create_project("orchard")
            service.remember(project="orchard", type="decision", niche=None,
                             content="Prune in winter.", metadata={"topic": "pruning"})
            key = agent_keys.create_key("gardener", default_project="orchard")
        before = seen()
        assert "orchard" in before
        accounts.create_user("member@example.test", _PASSWORD)  # not an administrator
        admin = accounts.create_user("boss@example.test", _PASSWORD, is_admin=True)
        accounts.create_user("second@example.test", _PASSWORD, is_admin=True)
        assert seen() == before
        assert oauth.bearer_caller(key["key"]).user_id == admin["id"]
        with system_cursor() as cur:
            cur.execute("SELECT count(*) AS n FROM fg_projects WHERE owner_user_id IS NULL")
            assert cur.fetchone()["n"] == 0
            cur.execute("SELECT count(*) AS n FROM fg_workspaces")
            assert cur.fetchone()["n"] == 3


# ---------------------------------------------------------------- daily tool counts


@pytest.fixture()
def counting(server):
    with system_tx() as cur:
        cur.execute("DELETE FROM fg_tool_calls")
    tool_calls.tally._waiting.clear()
    yield
    tool_calls.tally._waiting.clear()


def _counts() -> dict[str, int]:
    return {r["tool"]: r["calls"] for r in tool_calls.since(1)}


def test_a_servers_calls_are_counted_and_written_when_it_stops(server, counting):
    from mayinsa.interfaces.http_api import create_app

    key = server["alice"]["key"]["key"]
    for _ in range(2):  # a second run adds to the first one's numbers
        with TestClient(create_app()) as client:
            for name, arguments in (("list", {}), ("list", {}),
                                    ("search_memory", {"project": "no-such-project", "query": "x"}),
                                    ("context", {"project": "no-such-project"})):
                client.post("/mcp/", headers={"Authorization": f"Bearer {key}", **_MCP}, json={
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": name, "arguments": arguments}})
    assert _counts() == {"list": 4, "search_memory": 2, "context": 2}
    assert not tool_calls.tally.waiting()


def test_two_writes_at_once_never_carry_the_same_calls(counting, monkeypatch):
    """The server stops while the write of the minute is still on its way."""
    tool_calls.tally.add(("2026-12-23", "list"), 5)
    inside, go_on, add = threading.Event(), threading.Event(), tool_calls._add

    def slow(taken):
        inside.set()
        assert go_on.wait(10)
        add(taken)

    monkeypatch.setattr(tool_calls.tally, "_write", slow)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(tool_calls.tally.write_out)
        assert inside.wait(10)
        second = pool.submit(tool_calls.tally.write_out)
        time.sleep(0.2)
        go_on.set()
        first.result(10), second.result(10)
    with system_cursor() as cur:
        cur.execute("SELECT calls FROM fg_tool_calls")
        assert cur.fetchall() == [{"calls": 5}]


def test_a_count_that_could_not_be_written_waits_for_the_next_time(counting, monkeypatch):
    tool_calls.tally.add(("2026-12-23", "list"), 5)
    with monkeypatch.context() as broken:
        def down():
            raise psycopg.OperationalError("down")
        broken.setattr(tool_calls, "system_tx", down)
        with pytest.raises(psycopg.OperationalError):
            tool_calls.tally.write_out()
    assert tool_calls.tally.waiting() == {("2026-12-23", "list"): (5,)}
    tool_calls.tally.write_out()
    assert not tool_calls.tally.waiting()
    with system_cursor() as cur:
        cur.execute("SELECT day::text AS day, tool, calls FROM fg_tool_calls")
        assert cur.fetchall() == [{"day": "2026-12-23", "tool": "list", "calls": 5}]
