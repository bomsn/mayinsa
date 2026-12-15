"""End-to-end multi-tenant isolation enforced by Postgres RLS (mayinsa_rls + app.user_id)."""

from __future__ import annotations

import os
import re
import uuid
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from psycopg import errors as pg_errors, sql
from starlette.testclient import TestClient

from mayinsa import config, migrate, post_deploy
from mayinsa.core import accounts, service, transfer
from mayinsa.db import close_pool, system_cursor, system_tx
from mayinsa.interfaces.oauth import mint_access_token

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


def _sign_in_dashboard(client: TestClient, email: str, password: str) -> dict[str, str]:
    client.cookies.clear()
    page = client.get("/login")
    nonce = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    r = client.post(
        "/login",
        data={"email": email, "password": password, "csrf": nonce, "mode": "login"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/app", r.text
    csrf = client.get("/app/api/bootstrap").json()["csrf"]
    return {"X-CSRF-Token": csrf}


@pytest.fixture()
def multi_tenant_db(monkeypatch):
    """Isolated Postgres database with Stage 1 (0015) and Stage 2 backfill applied."""
    base_url = os.environ["DATABASE_URL"]
    parts = urlsplit(base_url)
    admin_url = urlunsplit(parts._replace(path="/postgres"))
    iso_db_name = f"mayinsa_rls_{uuid.uuid4().hex[:10]}_test"
    iso_url = urlunsplit(parts._replace(path=f"/{iso_db_name}"))

    with psycopg.connect(admin_url, autocommit=True) as adm:
        adm.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(iso_db_name)))

    saved_url = os.environ.get("DATABASE_URL")
    try:
        monkeypatch.setenv("DATABASE_URL", iso_url)
        monkeypatch.setenv("DOMAIN", "localhost")
        monkeypatch.setenv("API_TOKEN", "rls-static-operator-token-0123456789")
        monkeypatch.setenv("JWT_SECRET", "rls-test-jwt-secret-0123456789")
        monkeypatch.setenv("OAUTH_ENABLED", "true")
        monkeypatch.setenv("OPEN_SIGNUP", "true")
        close_pool()
        config.get_settings.cache_clear()

        migrate.apply_migrations(include_optional=False)

        # Seed legacy operator project + memory BEFORE backfill to prove ownership transfer.
        admin = accounts.create_user("admin-rls@example.test", "AdminPass123!", name="Admin", is_admin=True)
        service.create_project("legacy-ops")
        service.remember(
            project="legacy-ops", type="decision", niche=None,
            content="Legacy operator rule stays accessible after multi-tenant backfill.",
            metadata={"topic": "legacy"},
        )

        # Disable sqlite baseline mismatch by running Stage 2 post_deploy on iso_url.
        rep = post_deploy.run()
        assert rep["ok"], rep
        assert all(r["status"] == post_deploy.APPLIED for r in rep["results"]), rep

        yield iso_url, admin
    finally:
        close_pool()
        if saved_url is not None:
            monkeypatch.setenv("DATABASE_URL", saved_url)
        monkeypatch.undo()
        config.get_settings.cache_clear()
        with psycopg.connect(admin_url, autocommit=True) as adm:
            adm.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid()",
                (iso_db_name,),
            )
            adm.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(iso_db_name)))


def test_cross_tenant_isolation_and_rls_enforcement(multi_tenant_db):
    from mayinsa import identity
    from mayinsa.interfaces.http_api import create_app

    _, admin = multi_tenant_db

    with TestClient(create_app()) as client:
        # 1) Static API_TOKEN resolves to admin and sees ONLY legacy-ops + admin's global.
        r_admin_list = client.post(
            "/v1/list",
            headers={"Authorization": "Bearer rls-static-operator-token-0123456789"},
            json={},
        )
        assert r_admin_list.status_code == 200, r_admin_list.text
        admin_projects = {p["slug"] for p in r_admin_list.json()}
        assert {"global", "legacy-ops"} <= admin_projects

        # 2) Sign up User A and User B via Dashboard signup -> isolated global workspaces.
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
                  "metadata": {"aspect": "indent"}},
        )
        r_b_global = client.post(
            "/v1/remember", headers=hdr_b,
            json={"project": "global", "type": "preference", "content": "Bob prefers 2 spaces.",
                  "metadata": {"aspect": "indent"}},
        )
        assert r_a_global.status_code == 200 and r_b_global.status_code == 200

        with identity.acting_as(identity.Caller(actor=f"user:{uid_a}", user_id=uid_a)):
            service.create_project("acme")
        with identity.acting_as(identity.Caller(actor=f"user:{uid_b}", user_id=uid_b)):
            service.create_project("acme")

        # Create identical item #1 in each tenant's 'acme' + board claim + handoff + agent key.
        m_a = _mcp(client, tok_a, "remember", {
            "project": "acme", "type": "decision", "content": "Alice secret architecture decision.",
            "metadata": {"topic": "arch"},
        })
        m_b = _mcp(client, tok_b, "remember", {
            "project": "acme", "type": "decision", "content": "Bob secret architecture decision.",
            "metadata": {"topic": "arch"},
        })
        assert m_a.status_code == 200 and m_b.status_code == 200
        a_mem_resp = client.post(
            "/v1/remember", headers=hdr_a,
            json={"project": "acme", "type": "task", "content": "Alice private board task."},
        )
        assert a_mem_resp.status_code == 200
        a_task_id = a_mem_resp.json()["id"]
        a_task_ref = a_mem_resp.json()["item"]

        # Both tenants create per-agent keys with identical handle 'worker-a' and project 'acme'.
        csrf_a = _sign_in_dashboard(client, "alice-tenant@example.test", "AlicePass123!")
        key_a = client.post(
            "/app/api/agent-keys", headers=csrf_a,
            json={"agent": "worker-a", "default_project": "acme"},
        ).json()
        key_a_hdr = {"Authorization": f"Bearer {key_a['key']}"}

        csrf_b = _sign_in_dashboard(client, "bob-tenant@example.test", "BobPass123!")
        key_b = client.post(
            "/app/api/agent-keys", headers=csrf_b,
            json={"agent": "worker-a", "default_project": "acme"},
        ).json()
        key_b_hdr = {"Authorization": f"Bearer {key_b['key']}"}

        # Alice creates an agent proposal + claims a board task + sends handoff in Alice's workspace.
        assert client.post(
            "/v1/remember", headers=key_a_hdr,
            json={"type": "decision", "origin": "agent", "content": "Alice bot proposal."},
        ).status_code == 200
        assert client.post(
            "/v1/board/claim", headers=key_a_hdr,
            json={"item": a_task_ref, "note": "Alice working"},
        ).status_code == 200
        handoff_a = client.post(
            "/v1/handoff/send", headers=key_a_hdr,
            json={"item": a_task_ref, "to_agent": "worker-a",
                  "body": "Alice secret handoff payload."},
        )
        assert handoff_a.status_code == 200, handoff_a.text
        handoff_a_id = handoff_a.json()["id"]

        b_task_resp = client.post(
            "/v1/remember", headers=hdr_b,
            json={"project": "acme", "type": "task", "content": "Bob private task."},
        )
        assert b_task_resp.status_code == 200
        assert client.post(
            "/v1/board/claim", headers=key_b_hdr,
            json={"item": b_task_resp.json()["item"], "note": "Bob working"},
        ).status_code == 200

        # ---- Assert complete isolation from Bob's session & keys ----
        # 1) Bob never sees legacy-ops, Alice's global rule, or Alice's acme content anywhere.
        b_projects = client.post("/v1/list", headers=hdr_b, json={}).json()
        assert {p["slug"] for p in b_projects} == {"global", "acme"}

        b_ctx_mcp = _mcp(client, tok_b, "context", {"project": "acme"})
        b_ctx_text = b_ctx_mcp.json()["result"]["content"][0]["text"]
        assert "Bob secret" in b_ctx_text and "Bob prefers 2 spaces" in b_ctx_text
        assert "Alice" not in b_ctx_text and "Legacy operator" not in b_ctx_text

        b_search = client.post("/v1/search", headers=hdr_b, json={"project": "acme", "query": "Alice"})
        assert b_search.status_code == 200 and b_search.json()["items"] == []

        # 2) Cross-tenant direct UUID access (GET, UPDATE, FORGET, HANDOFF ACK) fails closed (404).
        assert client.post("/v1/get", headers=hdr_b, json={"items": [a_task_id]}).json()["items"] == []
        assert client.post("/v1/update", headers=hdr_b,
                           json={"item": a_task_id, "project": "acme", "status": "done"}).status_code == 404
        assert client.post("/v1/forget", headers=hdr_b,
                           json={"item": a_task_id, "project": "acme", "reason": "cross"}).status_code == 404
        assert client.post("/v1/handoff/ack", headers=hdr_b,
                           json={"id": handoff_a_id}).status_code == 404
        assert client.post("/v1/context", headers=hdr_b,
                           json={"project": "legacy-ops"}).status_code == 404

        # 3) Static operator API_TOKEN cannot see Bob's or Alice's 'acme' either.
        assert client.post(
            "/v1/context",
            headers={"Authorization": "Bearer rls-static-operator-token-0123456789"},
            json={"project": "acme"},
        ).status_code == 404

        # 4) Dashboard isolation for Bob (already signed in as Bob).
        assert {p["slug"] for p in client.get("/app/api/bootstrap").json()["projects"]} == {"global", "acme"}
        assert client.get(f"/app/api/memories/{a_task_id}").status_code == 404
        assert client.patch(f"/app/api/memories/{a_task_id}", headers=csrf_b,
                            json={"status": "done"}).status_code == 404
        assert client.post(f"/app/api/memories/{a_task_id}/archive", headers=csrf_b).status_code == 404
        assert client.post(f"/app/api/handoffs/{handoff_a_id}/ack", headers=csrf_b).status_code == 404
        assert all(k["id"] != key_a["id"] for k in client.get("/app/api/agent-keys").json()["keys"])
        assert client.delete(f"/app/api/agent-keys/{key_a['id']}", headers=csrf_b).status_code == 404
        bob_props = client.get("/app/api/proposals").json()
        assert bob_props["total_proposed"] == 0
        bob_board = client.get("/app/api/board").json()
        assert len(bob_board["items"]) == 1 and "Bob" in bob_board["items"][0]["text"]
        assert all("Alice" not in i["text"] for i in bob_board["items"])
        bob_handoffs = client.get("/app/api/handoffs").json()
        assert all("Alice" not in n["body"] for n in bob_handoffs["notes"])

        # 5) JSONL export & import under Alice's tenant stay 100% isolated (and never touch Bob).
        with identity.acting_as(identity.Caller(actor=f"user:{uid_a}", user_id=uid_a)):
            alice_dump = "\n".join(transfer.export().lines)
            assert "Alice secret" in alice_dump
            assert "Bob secret" not in alice_dump and "Legacy operator" not in alice_dump
            transfer.import_(alice_dump.splitlines(), replace=True)
            alice_after = transfer.export().lines
            assert any("Alice secret" in ln for ln in alice_after)
        with identity.acting_as(identity.Caller(actor=f"user:{uid_b}", user_id=uid_b)):
            assert "Bob secret" in "\n".join(transfer.export().lines)

        # 6) Deactivating Alice immediately blocks Alice's per-agent key with 401.
        accounts.set_active("alice-tenant@example.test", False)
        assert client.post("/v1/context", headers=key_a_hdr, json={}).status_code == 401
        assert client.post("/v1/context", headers=key_b_hdr, json={}).status_code == 200

    # 7) Direct Postgres verification of restricted mayinsa_rls role & fail-closed policies.
    with system_tx() as cur:
        cur.execute("SET LOCAL ROLE mayinsa_rls")
        for tbl in ("fg_projects", "fg_niches", "fg_types", "fg_memories", "fg_links",
                    "fg_board", "fg_board_trail", "fg_notes", "fg_agent_keys"):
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
