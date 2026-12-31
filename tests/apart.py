"""Two accounts on one server, and one of them asking for what is the other's: every route and
every tool, with the other's own names and ids. An extension's tests ask the same of what it adds."""

from __future__ import annotations

import contextlib
import itertools
import json
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from importlib.resources.abc import Traversable
from uuid import uuid4

import pytest
from fastapi.routing import iter_route_contexts
from starlette.routing import Route
from starlette.testclient import TestClient

from mayinsa import config, identity, migrate, post_deploy
from mayinsa.core import accounts, agent_keys, oauth_state, service, workspaces
from mayinsa.db import close_pool, cursor, system_cursor, system_tx
from mayinsa.interfaces import oauth
from tests.accounts import own_server

PASSWORD = "correct horse battery"
# Everything of Alice's a stranger could be shown; none of it is ever sent by the stranger.
SECRET = "wisteria"
TABLES = ("fg_niches", "fg_types", "fg_memories", "fg_links")  # with rows of a project's

_MCP = {"Accept": "application/json, text/event-stream"}
# What a form or a body of no declared shape is sent.
_IN_A_BODY = ("project", "slug", "default_project", "items", "item", "id", "type", "content", "body",
              "query", "topic", "note", "agent", "surfacing_policy", "email", "password")
_NAMES = frozenset({"project", "item", "items", "todo"})  # what says which one is meant


@dataclass(frozen=True)
class Added:
    """What an extension adds to a server, as far as it has to be kept apart."""

    schema: tuple[Traversable, ...] = ()  # the files that make its tables
    tables: tuple[str, ...] = ()
    # keeps something about a memory in each of its tables: (project, a word, its item) -> ids
    keep: Callable[[str, str, str], list[str]] = lambda project, word, item: []
    fields: Mapping[str, object] = field(default_factory=dict)  # what a stranger puts in its own
    # a field said beside others is refused before anything is looked up, so it is asked alone too
    alone: frozenset[str] = frozenset()


NOTHING = Added()


@contextlib.contextmanager
def two_accounts(added: Added = NOTHING) -> Iterator[tuple[str, dict[str, dict]]]:
    """A server's address, and Alice and Bob with something in every table a workspace reaches."""
    with own_server() as url:
        migrate.apply_migrations(include_optional=False, added=added.schema)
        assert post_deploy.run()["ok"]
        yield url, {name: _account(name, added) for name in ("alice", "bob")}


def _account(name: str, added: Added) -> dict:
    user = accounts.create_user(f"{name}@example.test", PASSWORD, email_verified=True)
    word = SECRET if name == "alice" else "daffodil"
    ids: list[str] = []
    with identity.acting_as(workspaces.caller(user["id"], actor=f"user:{user['id']}", agent="caller")):
        for project in ("shop", f"{name}-shop"):
            service.create_project(project, title=f"The {word} shop")
            service.create_niche(project, f"{word}/roses")
            rule = service.remember(
                project=project, type="decision", niche=f"{word}/roses", metadata={"topic": word},
                content=f"Orders of {word} ship on Mondays.", body=f"The {word} supplier said so.")
            task = service.remember(project=project, type="task", niche=None,
                                    content=f"Call the {word} grower.")
            same = service.remember(project=project, type="task", niche=None,
                                    content=f"Ring whoever grows the {word}.")
            service.update(same.id, project=project, merged_into=task.item)
            ids = [rule.id, task.id, *added.keep(project, word, task.item)]
        key = agent_keys.create_key(f"{word}-bot", default_project="shop", actor=user["email"])
    oauth_state.approve(user["id"], f"{word}-app")
    return {**user, "key": key, "client": f"{word}-app", "items": [rule.id, task.id], "ids": ids,
            "project": f"{name}-shop"}


def held(workspace_id: str, added: Added = NOTHING) -> str:
    """Every row of a workspace, as the database holds it."""
    out = {}
    with system_cursor() as cur:
        for table in ("fg_projects", "fg_agent_keys", "fg_oauth_approvals"):
            cur.execute(f"SELECT to_jsonb(t) - 'last_seen_at' AS row FROM {table} t "
                        "WHERE workspace_id = %s ORDER BY to_jsonb(t)::text", (workspace_id,))
            out[table] = [r["row"] for r in cur.fetchall()]
        for table in (*TABLES, *added.tables):
            cur.execute(f"SELECT to_jsonb(t) AS row FROM {table} t JOIN fg_projects p "
                        "ON p.id = t.project_id WHERE p.workspace_id = %s ORDER BY to_jsonb(t)::text",
                        (workspace_id,))
            out[table] = [r["row"] for r in cur.fetchall()]
    assert all(out.values()) or not out["fg_projects"], {t: len(r) for t, r in out.items()}
    return json.dumps(out, sort_keys=True)


def _asked_for(name: str, alice: dict, one: str, added: Added) -> object:
    """What a stranger who knows Alice's names and ids would put in this field."""
    return {
        "project": alice["project"], "slug": alice["project"], "default_project": alice["project"],
        "items": [one], "item": one, "id": one, "key_id": one,
        "supersedes": None, "merged_into": None, "client_id": alice["client"], "item_no": 1,
        "type": "decision", "content": "Hello.", "body": "Hello.", "query": "orders", "topic": "orders",
        "hint": "orders", "note": "Hello.", "agent": "caller",
        "surfacing_policy": "on_query", "email": alice["email"], "password": "not the password",
        "name": "x", "csrf": "x", "token": "x", "mode": "login", "history": True, "title": "Hello.",
        **{n: one if v is None else v for n, v in added.fields.items()},
    }.get(name)


def _filled(way: set[str], alice: dict, one: str, project: str | None, added: Added) -> dict:
    values = {n: v for n in way if (v := _asked_for(n, alice, one, added)) is not None}
    values.pop("project", None)
    return {**values, "project": project} if project else values


def _projects_to_name(alice: dict) -> tuple[str | None, ...]:
    """Hers, none, and the stranger's own: an id must not open what a name does not."""
    return alice["project"], None, "shop"


def _as_the_page_does(client) -> dict[str, str]:
    """What a page of the server's own interface sends with a change, where there is one."""
    me = client.get("/app/api/me")
    return {"X-CSRF-Token": me.json()["write_token"]} if me.status_code == 200 else {}


def _ways(fields: Iterable[str], added: Added) -> list[set[str]]:
    """Which of its fields a tool or a route is asked with: all that go together, and each that
    goes alone."""
    fields = set(fields)
    return [fields - added.alone, *({one} | fields & _NAMES for one in sorted(fields & added.alone))]


def _bodies(app) -> dict[tuple[str, str], set[str]]:
    """What the body of each route takes, where it says so: a field it has no use for is refused
    before anything is looked up."""
    said = app.openapi()
    shapes = said.get("components", {}).get("schemas", {})
    out = {}
    for path, methods in said["paths"].items():
        for method, about in methods.items():
            shape = (about.get("requestBody", {}).get("content", {}).get("application/json", {})
                     .get("schema", {}))
            shape = shapes.get(shape.get("$ref", "").rsplit("/", 1)[-1], shape)
            if "properties" in shape:
                out[method.upper(), path] = set(shape["properties"])
    return out


def every_route(app) -> set[tuple[str, str]]:
    return {(m, c.path) for c in iter_route_contexts(app.routes)
            if isinstance(c.original_route, Route) for m in c.methods - {"HEAD"}}


def ask_every_route(server: dict[str, dict], added: Added = NOTHING) -> tuple[int, int]:
    """Bob asks every route of the server for what is Alice's. How many he asked, and how many
    of his requests were answered at all."""
    from mayinsa.interfaces.http_api import create_app

    alice, bob = server["alice"], server["bob"]
    before = held(workspaces.personal_id(alice["id"]), added)
    bearer, _ = oauth.mint_access_token(bob["client"], bob["id"])
    app = create_app()
    routes, bodies = sorted(every_route(app)), _bodies(app)
    answered = 0
    with TestClient(app, raise_server_exceptions=False) as client:
        for method, path in routes:
            if path.endswith(("/sign-out", "/delete-account")):
                continue  # Bob's own account; neither takes anything of anybody else's
            client.cookies.clear()  # a route may have set its own
            client.cookies.set(oauth._SESSION_COOKIE, oauth.mint_session(bob["id"]))
            headers = {"Authorization": f"Bearer {bearer}", **_as_the_page_does(client)}
            ways = _ways(bodies.get((method, path), (*_IN_A_BODY, *added.fields)), added)
            for one, project, way in itertools.product((*alice["ids"], alice["key"]["id"]),
                                                       _projects_to_name(alice), ways):
                body = _filled(way, alice, one, project, added)
                url = re.sub(r"\{(\w+)\}",
                             lambda m: str(_asked_for(m.group(1), alice, one, added)), path)
                reply = client.request(
                    method, url, follow_redirects=False, headers=headers,
                    params={k: v for k, v in {"project": project, "query": "orders"}.items() if v}
                    if method == "GET" else None,
                    json=None if method == "GET" else body)
                answered += reply.status_code < 400
                assert reply.status_code < 500, (method, path, reply.text)
                assert SECRET not in reply.text, (method, path, reply.text)
    assert held(workspaces.personal_id(alice["id"]), added) == before
    return len(routes), answered


def ask_every_tool(server: dict[str, dict], added: Added = NOTHING) -> int:
    """The same of every tool, as an app and with a key. How many tools he asked."""
    from mayinsa.interfaces.http_api import create_app

    alice, bob = server["alice"], server["bob"]
    before = held(workspaces.personal_id(alice["id"]), added)
    bearer, _ = oauth.mint_access_token(bob["client"], bob["id"])

    def rpc(token, method, params):
        return client.post("/mcp/", headers={"Authorization": f"Bearer {token}", **_MCP},
                           json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).json()

    with TestClient(create_app()) as client:
        tools = rpc(bearer, "tools/list", {})["result"]["tools"]
        for token, tool in itertools.product((bearer, bob["key"]["key"]), tools):
            for way, one, project in itertools.product(
                    _ways(tool["inputSchema"]["properties"], added),
                    (*alice["ids"], "#1", f"{alice['project']}#1"), _projects_to_name(alice)):
                arguments = _filled(way, alice, one, project, added)
                reply = rpc(token, "tools/call", {"name": tool["name"], "arguments": arguments})
                assert SECRET not in json.dumps(reply), (tool["name"], arguments, reply)
        # the same question from Alice does show it: the check above can fail
        mine = rpc(alice["key"]["key"], "tools/call",
                   {"name": "context", "arguments": {"project": alice["project"]}})
        assert SECRET in json.dumps(mine)
    assert held(workspaces.personal_id(alice["id"]), added) == before
    return len(tools)


def moves_whole(server: dict[str, dict], tables: tuple[str, ...]) -> None:
    """A project that goes to another workspace takes its rows in ``tables`` along."""
    alice, bob = (server[n] for n in ("alice", "bob"))
    ours, theirs = (workspaces.personal_id(u["id"]) for u in (alice, bob))

    def rows(user):
        with identity.acting_as(workspaces.caller(user["id"])), cursor() as cur:
            out = {}
            for table in tables:
                cur.execute(f"SELECT count(*) AS n FROM {table} t JOIN fg_projects p "
                            "ON p.id = t.project_id WHERE p.slug = %s", (alice["project"],))
                out[table] = cur.fetchone()["n"]
            return out

    def move(to):
        with system_tx() as cur:
            cur.execute("UPDATE fg_projects SET workspace_id = %s WHERE id = "
                        "(SELECT project_id FROM fg_memories WHERE id = %s)", (to, alice["items"][0]))
            assert cur.rowcount == 1

    with system_tx() as cur:  # a name Bob does not use yet, whatever ran before
        cur.execute("DELETE FROM fg_projects WHERE workspace_id = %s AND slug = %s",
                    (theirs, alice["project"]))
    had = rows(alice)
    assert all(had.values()), had
    move(theirs)
    try:
        assert rows(alice) == dict.fromkeys(tables, 0)
        assert rows(bob) == had
    finally:
        move(ours)
    assert rows(alice) == had


def shows_nobody(server: dict[str, dict], tables: tuple[str, ...]) -> None:
    """A workspace nobody has, and a request whose person was never named, reach no row."""
    nobody = identity.Caller(user_id=server["alice"]["id"], workspace_id=str(uuid4()))
    with identity.acting_as(nobody), cursor() as cur:
        for table in tables:
            cur.execute(f"SELECT count(*) AS n FROM {table}")
            assert cur.fetchone()["n"] == 0, table
    with system_tx() as cur:
        cur.execute("SET LOCAL ROLE mayinsa_rls")
        for table in tables:
            cur.execute(f"SELECT count(*) AS n FROM {table}")
            assert cur.fetchone()["n"] == 0, table


def names_who_wrote(server: dict[str, dict], tables: tuple[str, ...]) -> None:
    alice = server["alice"]
    with system_cursor() as cur:
        for table in tables:
            cur.execute(f"SELECT DISTINCT t.actor_user_id::text AS who FROM {table} t "
                        "JOIN fg_projects p ON p.id = t.project_id WHERE p.owner_user_id = %s",
                        (alice["id"],))
            assert [r["who"] for r in cur.fetchall()] == [alice["id"]], table


@contextlib.contextmanager
def served(url: str) -> Iterator[None]:
    """The service on that server, whatever a test before did."""
    with pytest.MonkeyPatch.context() as env:
        env.setenv("DATABASE_URL", url)
        close_pool()
        config.get_settings.cache_clear()
        yield
    close_pool()
    config.get_settings.cache_clear()
