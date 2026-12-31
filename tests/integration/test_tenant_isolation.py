"""End-to-end multi-tenant isolation enforced by Postgres RLS (mayinsa_rls + app.user_id)."""

from __future__ import annotations

import re

import pytest
from psycopg import errors as pg_errors
from starlette.testclient import TestClient

from mayinsa import identity, migrate, post_deploy
from mayinsa.core import accounts, agent_keys, service, transfer, workspaces
from mayinsa.core.errors import NotFound
from mayinsa.db import system_cursor, system_tx
from mayinsa.interfaces.oauth import mint_access_token
from tests.accounts import own_server

pytestmark = pytest.mark.postgres_only

_MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}


def _mcp(client: TestClient, token: str, tool: str, args: dict, req_id: int = 1):
    return client.post(
        "/mcp/",
        headers={"Authorization": f"Bearer {token}", **_MCP_HEADERS},
        json={
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {"name": tool, "arguments": args},
        },
    )


@pytest.fixture()
def multi_tenant_db():
    """A server with one administrator, both migration stages applied."""
    with own_server(API_TOKEN="rls-static-operator-token-0123456789") as url:
        migrate.apply_migrations(include_optional=False)
        admin = accounts.create_user("admin-rls@example.test", "AdminPass123!", name="Admin", is_admin=True)
        with identity.acting_as(workspaces.caller(admin["id"])):
            service.create_project("first-shop")
            service.remember(
                project="first-shop", type="decision", niche=None,
                content="Operator rule: refunds need a second look.",
                metadata={"topic": "refunds"},
            )
        rep = post_deploy.run()
        assert rep["ok"], rep
        assert all(r["status"] == post_deploy.APPLIED for r in rep["results"]), rep
        yield url, admin


def test_cross_tenant_isolation_and_rls_enforcement(multi_tenant_db):
    from mayinsa.interfaces.http_api import create_app

    _, admin = multi_tenant_db

    with TestClient(create_app()) as client:
        # 1) Static API_TOKEN resolves to admin and sees ONLY first-shop + admin's global.
        r_admin_list = client.post(
            "/v1/list",
            headers={"Authorization": "Bearer rls-static-operator-token-0123456789"},
            json={},
        )
        assert r_admin_list.status_code == 200, r_admin_list.text
        admin_projects = {p["slug"] for p in r_admin_list.json()}
        assert {"global", "first-shop"} <= admin_projects

        # 2) Sign up User A and User B on the sign-up page -> isolated global workspaces.
        def signup_via_web(email: str, pw: str) -> str:
            c = TestClient(create_app())
            page = c.get("/login?mode=signup")
            nonce = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
            res = c.post(
                "/login",
                data={"email": email, "password": pw, "csrf": nonce, "mode": "signup"},
                follow_redirects=False,
            )
            assert res.status_code == 303 and res.headers["location"] == "/app", res.text
            c.close()
            u = accounts.authenticate(email, pw)
            assert u is not None
            return u["id"]

        uid_a = signup_via_web("alice-tenant@example.test", "AlicePass123!")
        uid_b = signup_via_web("bob-tenant@example.test", "BobPass123!")
        assert uid_a != uid_b and uid_a != admin["id"]

        from mayinsa.core import oauth_state

        oauth_state.approve(uid_a, "client-a")
        oauth_state.approve(uid_b, "client-b")
        tok_a, _ = mint_access_token("client-a", uid_a)
        tok_b, _ = mint_access_token("client-b", uid_b)
        hdr_a = {"Authorization": f"Bearer {tok_a}"}
        hdr_b = {"Authorization": f"Bearer {tok_b}"}

        # Both User A and User B have their own 'global' AND create identically named 'acme'.
        r_a_global = client.post(
            "/v1/remember", headers=hdr_a,
            json={"project": "global", "type": "preference", "content": "Alice prefers tabs.",
                  "metadata": {"aspect": "indent"}, "origin": "user"},
        )
        r_b_global = client.post(
            "/v1/remember", headers=hdr_b,
            json={"project": "global", "type": "preference", "content": "Bob prefers 2 spaces.",
                  "metadata": {"aspect": "indent"}, "origin": "user"},
        )
        assert r_a_global.status_code == 200 and r_b_global.status_code == 200

        with identity.acting_as(workspaces.caller(uid_a, actor=f"user:{uid_a}")):
            service.create_project("acme")
        with identity.acting_as(workspaces.caller(uid_b, actor=f"user:{uid_b}")):
            service.create_project("acme")

        # Create identical item #1 in each tenant's 'acme' + agent key.
        m_a = _mcp(client, tok_a, "remember", {
            "project": "acme", "type": "decision", "content": "Alice secret architecture decision.",
            "metadata": {"topic": "arch"}, "origin": "user",
        })
        m_b = _mcp(client, tok_b, "remember", {
            "project": "acme", "type": "decision", "content": "Bob secret architecture decision.",
            "metadata": {"topic": "arch"}, "origin": "user",
        })
        assert m_a.status_code == 200 and m_b.status_code == 200
        a_mem_resp = client.post(
            "/v1/remember", headers=hdr_a,
            json={"project": "acme", "type": "task", "content": "Alice private task."},
        )
        assert a_mem_resp.status_code == 200
        a_task_id = a_mem_resp.json()["id"]

        # Both tenants create per-agent keys with identical handle 'worker-a' and project 'acme'.
        def key_header(uid: str) -> tuple[str, dict[str, str]]:
            with identity.acting_as(workspaces.caller(uid)):
                made = agent_keys.create_key("worker-a", default_project="acme")
            return made["id"], {"Authorization": f"Bearer {made['key']}"}

        key_a_id, key_a_hdr = key_header(uid_a)
        _, key_b_hdr = key_header(uid_b)

        # Alice's app proposes a rule in Alice's workspace.
        assert client.post(
            "/v1/remember", headers=key_a_hdr,
            json={"type": "decision", "origin": "agent", "content": "Alice bot proposal."},
        ).status_code == 200
        assert client.post(
            "/v1/remember", headers=hdr_b,
            json={"project": "acme", "type": "task", "content": "Bob private task."},
        ).status_code == 200

        # ---- Assert complete isolation from Bob's session & keys ----
        # 1) Bob never sees first-shop, Alice's global rule, or Alice's acme content anywhere.
        b_projects = client.post("/v1/list", headers=hdr_b, json={}).json()
        assert {p["slug"] for p in b_projects} == {"global", "acme"}

        b_ctx_mcp = _mcp(client, tok_b, "context", {"project": "acme"})
        b_ctx_text = b_ctx_mcp.json()["result"]["content"][0]["text"]
        assert "Bob secret" in b_ctx_text and "Bob prefers 2 spaces" in b_ctx_text
        assert "Alice" not in b_ctx_text and "Operator rule" not in b_ctx_text

        b_search = client.post("/v1/search", headers=hdr_b, json={"project": "acme", "query": "Alice"})
        assert b_search.status_code == 200 and b_search.json()["items"] == []

        # 2) Cross-tenant direct UUID access (GET, UPDATE, FORGET) fails closed (404).
        assert client.post("/v1/get", headers=hdr_b, json={"items": [a_task_id]}).json()["items"] == []
        assert client.post("/v1/update", headers=hdr_b,
                           json={"item": a_task_id, "project": "acme", "status": "done"}).status_code == 404
        assert client.post("/v1/forget", headers=hdr_b,
                           json={"item": a_task_id, "project": "acme", "reason": "cross"}).status_code == 404
        assert client.post("/v1/context", headers=hdr_b,
                           json={"project": "first-shop"}).status_code == 404

        # 3) Static operator API_TOKEN cannot see Bob's or Alice's 'acme' either.
        assert client.post(
            "/v1/context",
            headers={"Authorization": "Bearer rls-static-operator-token-0123456789"},
            json={"project": "acme"},
        ).status_code == 404

        # 4) What reads across projects stays Bob's too, and so do his keys.
        with identity.acting_as(workspaces.caller(uid_b, actor=f"user:{uid_b}")):
            assert service.proposals(since="all").total_proposed == 0
            assert all(k["id"] != key_a_id for k in agent_keys.list_keys())
            with pytest.raises(NotFound):
                agent_keys.revoke_key(key_a_id)

        # 5) JSONL export & import under Alice's tenant stay 100% isolated (and never touch Bob).
        with identity.acting_as(workspaces.caller(uid_a, actor=f"user:{uid_a}")):
            alice_dump = "\n".join(transfer.export().lines)
            assert "Alice secret" in alice_dump
            assert "Bob secret" not in alice_dump and "Operator rule" not in alice_dump
            transfer.import_(alice_dump.splitlines(), replace=True)
            alice_after = transfer.export().lines
            assert any("Alice secret" in ln for ln in alice_after)
        with identity.acting_as(workspaces.caller(uid_b, actor=f"user:{uid_b}")):
            assert "Bob secret" in "\n".join(transfer.export().lines)

        # 6) Deactivating Alice immediately blocks Alice's per-agent key with 401.
        accounts.set_active("alice-tenant@example.test", False)
        assert client.post("/v1/context", headers=key_a_hdr, json={}).status_code == 401
        assert client.post("/v1/context", headers=key_b_hdr, json={}).status_code == 200

    # 7) Direct Postgres verification of restricted mayinsa_rls role & fail-closed policies.
    with system_tx() as cur:
        cur.execute("SET LOCAL ROLE mayinsa_rls")
        for tbl in ("fg_projects", "fg_niches", "fg_types", "fg_memories", "fg_links",
                    "fg_agent_keys"):
            cur.execute(f"SELECT count(*) AS n FROM {tbl}")
            assert cur.fetchone()["n"] == 0, f"{tbl} leaked rows without app.user_id"

    with system_cursor() as cur:
        for priv_tbl in ("fg_users", "fg_oauth_state", "fg_oauth_approvals", "fg_audit_log"):
            with pytest.raises(pg_errors.InsufficientPrivilege):
                cur.connection.execute("BEGIN")
                try:
                    cur.execute("SET LOCAL ROLE mayinsa_rls")
                    cur.execute(f"SELECT count(*) FROM {priv_tbl}")
                finally:
                    cur.connection.execute("ROLLBACK")
