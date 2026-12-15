"""Hosted per-agent keys: schema, hashing, one-time reveal, auth middleware,
MCP & HTTP /v1 end-to-end attribution/defaults, last_seen throttling, immediate
revocation, audit log, and Dashboard /app/api/agent-keys security."""

from __future__ import annotations

import re
import uuid

import pytest
from starlette.testclient import TestClient

from mayinsa import config, identity, names
from mayinsa.core import accounts, agent_keys, service
from mayinsa.core.errors import InvalidInput, NotFound
from mayinsa.db import fetch_all, fetch_one, tx

pytestmark = pytest.mark.postgres_only  # hosted agent keys are a server feature, Postgres only

_MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}


@pytest.fixture
def app_client(db, monkeypatch):
    monkeypatch.setenv("DOMAIN", "localhost")
    monkeypatch.setenv("API_TOKEN", "static-f3-test-token")
    monkeypatch.setenv("JWT_SECRET", "f3-test-signing-key-0123456789")
    config.get_settings.cache_clear()
    email = f"f3-{uuid.uuid4().hex[:10]}@example.com"
    user = accounts.create_user(email, "correct horse battery", name="Owner", is_admin=True)
    created_ids: list[str] = []
    from mayinsa.interfaces.http_api import create_app
    with TestClient(create_app()) as client:
        yield client, user, created_ids
    with tx() as cur:
        if created_ids:
            cur.execute("DELETE FROM fg_agent_keys WHERE id = ANY(%s::uuid[])", (created_ids,))
        cur.execute("DELETE FROM fg_agent_keys WHERE created_by = %s", (email,))
        cur.execute("DELETE FROM fg_users WHERE id = %s", (user["id"],))
    config.get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _own_fixture_project(request):
    if "app_client" in request.fixturenames and "project" in request.fixturenames:
        _, user, _ = request.getfixturevalue("app_client")
        slug = request.getfixturevalue("project")
        with tx() as cur:
            cur.execute("UPDATE fg_projects SET owner_user_id = %s WHERE slug = %s",
                        (user["id"], slug))


def _sign_in(client: TestClient, user: dict) -> dict[str, str]:
    page = client.get("/login")
    nonce = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    r = client.post("/login", data={"email": user["email"], "password": "correct horse battery",
                                    "csrf": nonce}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/app"
    return {"X-CSRF-Token": client.get("/app/api/bootstrap").json()["csrf"]}


def test_create_list_authenticate_and_revoke_core(db, project):
    """Keys are stored hashed only, returned in plaintext once, audited on create/revoke,
    authenticate to server-side Caller, stamp last_seen_at, and fail immediately on revoke."""
    created = agent_keys.create_key(
        "Support Bot", default_project=project, default_niche="support/billing",
        actor="owner@example.com",
    )
    key_id = created["id"]
    raw = created["key"]
    try:
        assert created["agent"] == "support-bot"
        assert created["default_project"] == project
        assert created["default_niche"] == "support/billing"
        assert raw.startswith(f"{names.APP}_ak_") and len(raw) >= len(names.APP) + 36
        assert created["key_prefix"].startswith(f"{names.APP}_ak_")
        assert created["key_prefix"] != raw and "..." in created["key_prefix"]
        assert created["last_seen_at"] is None and created["revoked_at"] is None

        # Stored as SHA-256 hash only: plaintext never appears in DB or audit log.
        row = fetch_one("SELECT key_hash, key_prefix, agent FROM fg_agent_keys WHERE id = %s",
                        (key_id,))
        assert row is not None
        assert row["key_hash"] != raw and len(row["key_hash"]) == 64
        assert raw not in row["key_hash"] and raw not in row["key_prefix"]

        # list_keys never returns plaintext or key_hash.
        listed = [k for k in agent_keys.list_keys() if k["id"] == key_id]
        assert len(listed) == 1
        assert "key" not in listed[0] and "key_hash" not in listed[0]
        assert listed[0]["agent"] == "support-bot"

        # Audit row written on creation without leaking secret.
        audits = fetch_all(
            "SELECT action, actor, detail FROM fg_audit_log WHERE memory_id = %s ORDER BY id",
            (key_id,),
        )
        assert len(audits) == 1 and audits[0]["action"] == "create_agent_key"
        assert audits[0]["actor"] == "owner@example.com"
        assert raw not in str(audits[0]["detail"])

        # Authenticate succeeds, returns exact server-side Caller, and stamps last_seen_at.
        caller = agent_keys.authenticate(raw)
        assert caller is not None
        assert caller.actor == f"agent-key:{key_id}"
        assert caller.agent == "support-bot"
        assert caller.default_project == project
        assert caller.default_niche == "support/billing"
        assert caller.client is None
        seen_row = fetch_one("SELECT last_seen_at FROM fg_agent_keys WHERE id = %s", (key_id,))
        assert seen_row["last_seen_at"] is not None

        # Wrong key and non-prefixed tokens return None.
        assert agent_keys.authenticate(raw[:-1] + ("A" if raw[-1] != "A" else "B")) is None
        assert agent_keys.authenticate("not-an-agent-key") is None

        # Revoke immediately blocks authentication and records an audit entry.
        revoked = agent_keys.revoke_key(key_id, actor="owner@example.com")
        assert revoked["revoked"] is True and revoked["revoked_at"] is not None
        assert agent_keys.authenticate(raw) is None
        # Idempotent second revoke does not duplicate audit rows.
        agent_keys.revoke_key(key_id, actor="owner@example.com")
        audits = fetch_all(
            "SELECT action, actor FROM fg_audit_log WHERE memory_id = %s ORDER BY id",
            (key_id,),
        )
        assert [a["action"] for a in audits] == ["create_agent_key", "revoke_agent_key"]
    finally:
        with tx() as cur:
            cur.execute("DELETE FROM fg_agent_keys WHERE id = %s", (key_id,))


def test_create_key_validation_and_rotation(db, project):
    """Bad handles, missing projects, '/' niche, or global+department are rejected cleanly;
    two active keys may share one handle for zero-downtime rotation."""
    with pytest.raises(InvalidInput):
        agent_keys.create_key("!!!")
    with pytest.raises(NotFound):
        agent_keys.create_key("bot", default_project=f"missing-{uuid.uuid4().hex[:8]}")
    with pytest.raises(InvalidInput):
        agent_keys.create_key("bot", default_project=project, default_niche="/")
    with pytest.raises(InvalidInput):
        agent_keys.create_key("bot", default_project="global", default_niche="support")
    with pytest.raises(InvalidInput):
        agent_keys.revoke_key("not-a-uuid")
    with pytest.raises(NotFound):
        agent_keys.revoke_key(str(uuid.uuid4()))

    k1 = agent_keys.create_key("rotator", default_project=project)
    k2 = agent_keys.create_key("rotator", default_project=project)
    try:
        assert k1["id"] != k2["id"] and k1["key"] != k2["key"]
        assert agent_keys.authenticate(k1["key"]).agent == "rotator"
        assert agent_keys.authenticate(k2["key"]).agent == "rotator"
        agent_keys.revoke_key(k1["id"])
        assert agent_keys.authenticate(k1["key"]) is None
        assert agent_keys.authenticate(k2["key"]).agent == "rotator"
    finally:
        with tx() as cur:
            cur.execute("DELETE FROM fg_agent_keys WHERE id = ANY(%s::uuid[])",
                        ([k1["id"], k2["id"]],))


def test_agent_key_works_when_oauth_disabled(app_client, project, monkeypatch):
    """Turning OAUTH_ENABLED=false disables OAuth JWTs but keeps hosted per-agent keys working."""
    client, user, created_ids = app_client
    with identity.acting_as(identity.Caller(actor=user["email"], user_id=user["id"])):
        k = agent_keys.create_key("ops-bot", default_project=project, actor=user["email"])
    created_ids.append(k["id"])

    monkeypatch.setenv("OAUTH_ENABLED", "false")
    config.get_settings.cache_clear()
    r = client.post("/v1/context", json={}, headers={"Authorization": f"Bearer {k['key']}"})
    assert r.status_code == 200, r.text
    assert r.json()["scope"]["project"] == project


def test_end_to_end_http_and_mcp_attribution_defaults_and_revocation(app_client, project):
    """Dashboard creates a key; the key works on /mcp and /v1/* with server-side agent
    attribution, default project, default niche (scoped to default project only), updates
    last_seen_at, and immediately 401s after revocation in the dashboard."""
    client, user, created_ids = app_client
    other = f"other-{uuid.uuid4().hex[:8]}"
    service.create_project(other)
    with tx() as cur:
        cur.execute("UPDATE fg_projects SET owner_user_id = %s WHERE slug = %s", (user["id"], other))
    try:
        # Unauthenticated dashboard agent-keys endpoints return 401.
        assert client.get("/app/api/agent-keys").status_code == 401
        assert client.post("/app/api/agent-keys", json={"agent": "bot"}).status_code == 401

        csrf = _sign_in(client, user)
        # Missing CSRF returns 403.
        assert client.post("/app/api/agent-keys", json={"agent": "support-bot"}).status_code == 403

        res = client.post("/app/api/agent-keys", headers=csrf, json={
            "agent": "support-bot",
            "default_project": project,
            "default_niche": "support",
        })
        assert res.status_code == 200, res.text
        created = res.json()
        key_id = created["id"]
        raw_key = created["key"]
        created_ids.append(key_id)
        assert res.headers["cache-control"] == "no-store"

        # Listing never exposes raw key and carries Cache-Control: no-store.
        list_resp = client.get("/app/api/agent-keys")
        assert list_resp.headers["cache-control"] == "no-store"
        listing = list_resp.json()
        assert listing["endpoint"].endswith("/mcp")
        assert listing["app"] == names.APP
        row = next(k for k in listing["keys"] if k["id"] == key_id)
        assert "key" not in row and "key_hash" not in row and row["last_seen_at"] is None

        # Bearer-vs-cookie isolation: an agent key alone cannot manage keys on /app/api/*.
        from mayinsa.interfaces.http_api import create_app
        with TestClient(create_app()) as anon:
            ak_auth = {"Authorization": f"Bearer {raw_key}"}
            assert anon.get("/app/api/agent-keys", headers=ak_auth).status_code == 401
            assert anon.post("/app/api/agent-keys", headers=ak_auth, json={"agent": "x"}).status_code == 401
            assert anon.delete(f"/app/api/agent-keys/{key_id}", headers=ak_auth).status_code == 401

        auth = {"Authorization": f"Bearer {raw_key}", "User-Agent": "claude-code/2.1"}

        # 1) HTTP /v1/remember omitting project & niche uses key's defaults + stamps agent.
        w = client.post("/v1/remember", headers=auth, json={
            "type": "decision",
            "content": "Support replies always include the order reference number.",
            "metadata": {"topic": "order-ref"},
            "origin": "agent",
        })
        assert w.status_code == 200, w.text
        wid = w.json()["id"]
        mem = fetch_one(
            "SELECT m.created_by, m.agent, m.client, m.status, n.slug AS niche, p.slug AS project "
            "FROM fg_memories m JOIN fg_projects p ON p.id = m.project_id "
            "LEFT JOIN fg_niches n ON n.id = m.niche_id WHERE m.id = %s",
            (wid,),
        )
        assert mem["project"] == project
        assert mem["niche"] == "support"
        assert mem["agent"] == "support-bot"
        assert mem["created_by"] == f"agent-key:{key_id}"
        assert mem["client"] == "claude-code/2.1"
        assert mem["status"] == "proposed"

        # 2) Writing to a DIFFERENT project must NOT leak the key's default_niche there.
        w_other = client.post("/v1/remember", headers=auth, json={
            "project": other, "type": "idea",
            "content": "Cross-project idea should land project-wide, not in support.",
        })
        assert w_other.status_code == 200, w_other.text
        mem_other = fetch_one(
            "SELECT m.agent, n.slug AS niche FROM fg_memories m "
            "LEFT JOIN fg_niches n ON n.id = m.niche_id WHERE m.id = %s",
            (w_other.json()["id"],),
        )
        assert mem_other["agent"] == "support-bot"
        assert mem_other["niche"] is None

        # 3) HTTP /v1/get and /v1/list with filters resolve bare #n / default_project.
        g = client.post("/v1/get", headers=auth, json={"items": [w.json()["item"]]})
        assert g.status_code == 200 and len(g.json()["items"]) == 1
        assert g.json()["items"][0]["agent"] == "support-bot"
        ls = client.post("/v1/list", headers=auth, json={"agent": "support-bot"})
        assert ls.status_code == 200 and ls.json()["project"] == project

        # 4) Real MCP tools/call over /mcp/ with the agent key.
        mcp_call = client.post("/mcp/", headers={**auth, **_MCP_HEADERS}, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "remember", "arguments": {
                "project": project, "type": "idea",
                "content": "Add canned macro templates for refund status checks.",
            }},
        })
        assert mcp_call.status_code == 200, mcp_call.text
        text_out = mcp_call.json()["result"]["content"][0]["text"]
        assert "stored #" in text_out

        # MCP get with omitted project resolves bare #n via key's default_project.
        item_ref = re.search(r"#\d+", text_out).group(0)
        mcp_get = client.post("/mcp/", headers={**auth, **_MCP_HEADERS}, json={
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "get", "arguments": {"items": [item_ref]}},
        })
        assert mcp_get.status_code == 200, mcp_get.text
        get_text = mcp_get.json()["result"]["content"][0]["text"]
        assert "support-bot" in get_text and "canned macro templates" in get_text

        # MCP context shows the department pack with agent provenance.
        mcp_ctx = client.post("/mcp/", headers={**auth, **_MCP_HEADERS}, json={
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "context", "arguments": {"project": project}},
        })
        assert mcp_ctx.status_code == 200, mcp_ctx.text
        assert f"{project} / support" in mcp_ctx.json()["result"]["content"][0]["text"]

        # MCP context with blank project resolves key's default_project, and list with
        # filters resolves default_project while bare list() still lists projects.
        mcp_blank = client.post("/mcp/", headers={**auth, **_MCP_HEADERS}, json={
            "jsonrpc": "2.0", "id": 31, "method": "tools/call",
            "params": {"name": "context", "arguments": {"project": ""}},
        })
        assert mcp_blank.status_code == 200 and f"{project} / support" in mcp_blank.json()["result"]["content"][0]["text"]
        mcp_list = client.post("/mcp/", headers={**auth, **_MCP_HEADERS}, json={
            "jsonrpc": "2.0", "id": 32, "method": "tools/call",
            "params": {"name": "list", "arguments": {"agent": "support-bot"}},
        })
        assert mcp_list.status_code == 200 and f"{project}:" in mcp_list.json()["result"]["content"][0]["text"]
        mcp_projects = client.post("/mcp/", headers={**auth, **_MCP_HEADERS}, json={
            "jsonrpc": "2.0", "id": 33, "method": "tools/call",
            "params": {"name": "list", "arguments": {}},
        })
        assert mcp_projects.status_code == 200 and "Projects (" in mcp_projects.json()["result"]["content"][0]["text"]

        # Dashboard listing now reflects last_seen_at.
        after_use = next(k for k in client.get("/app/api/agent-keys").json()["keys"]
                         if k["id"] == key_id)
        assert after_use["last_seen_at"] is not None

        # Revoke rejects missing CSRF and foreign Origin before succeeding with CSRF.
        assert client.delete(f"/app/api/agent-keys/{key_id}").status_code == 403
        assert client.delete(f"/app/api/agent-keys/{key_id}",
                             headers={**csrf, "Origin": "https://evil.example"}).status_code == 403
        rev = client.delete(f"/app/api/agent-keys/{key_id}", headers=csrf)
        assert rev.status_code == 200 and rev.json()["revoked"] is True
        assert rev.headers["cache-control"] == "no-store"

        assert client.post("/v1/context", headers=auth, json={"project": project}).status_code == 401
        assert client.post("/mcp/", headers={**auth, **_MCP_HEADERS}, json={
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": "context", "arguments": {"project": project}},
        }).status_code == 401

        # Static bearer token still works unaffected.
        assert client.post("/v1/context", headers={"Authorization": "Bearer static-f3-test-token"},
                           json={"project": project}).status_code == 200
    finally:
        with tx() as cur:
            cur.execute("DELETE FROM fg_projects WHERE slug = %s", (other,))


def test_last_seen_throttled_and_rate_limit_never_receives_raw_key(app_client, project, monkeypatch):
    """Hot calls within 1 minute skip last_seen_at writes (updating again once stale),
    and BearerAuthMiddleware passes the key ID -- never raw secret bytes -- to rate limiting."""
    from mayinsa.interfaces import http_api

    client, user, created_ids = app_client
    with identity.acting_as(identity.Caller(actor=user["email"], user_id=user["id"])):
        k = agent_keys.create_key("throttled-bot", default_project=project, actor=user["email"])
    created_ids.append(k["id"])

    seen_rl_ids: list[str] = []
    monkeypatch.setattr(http_api, "allow", lambda ident: (seen_rl_ids.append(ident), True)[1])

    auth = {"Authorization": f"Bearer {k['key']}"}
    assert client.post("/v1/context", headers=auth, json={}).status_code == 200
    first_seen = fetch_one("SELECT last_seen_at FROM fg_agent_keys WHERE id = %s",
                           (k["id"],))["last_seen_at"]
    assert first_seen is not None
    assert seen_rl_ids == [f"agent-key:{k['id']}"]
    assert k["key"] not in seen_rl_ids[0] and k["key"][-8:] not in seen_rl_ids[0]

    # Second immediate call skips _touch_last_seen completely (no second DB write).
    touches = 0
    real_touch = agent_keys._touch_last_seen
    def counted_touch(kid):
        nonlocal touches
        touches += 1
        return real_touch(kid)
    monkeypatch.setattr(agent_keys, "_touch_last_seen", counted_touch)
    assert client.post("/v1/context", headers=auth, json={}).status_code == 200
    assert touches == 0
    # Even a direct concurrent _touch_last_seen call within 1 minute skips the UPDATE.
    real_touch(k["id"])
    second_seen = fetch_one("SELECT last_seen_at FROM fg_agent_keys WHERE id = %s",
                            (k["id"],))["last_seen_at"]
    assert second_seen == first_seen

    # Age last_seen_at past 1 minute -> next call stamps a fresher timestamp.
    with tx() as cur:
        cur.execute(
            "UPDATE fg_agent_keys SET last_seen_at = now() - interval '2 minutes' WHERE id = %s",
            (k["id"],),
        )
    assert client.post("/v1/context", headers=auth, json={}).status_code == 200
    assert touches == 1
    refreshed = fetch_one("SELECT last_seen_at FROM fg_agent_keys WHERE id = %s",
                          (k["id"],))["last_seen_at"]
    assert refreshed > first_seen


def test_agent_key_authenticates_even_when_api_token_is_empty(db, project, monkeypatch):
    """In local Postgres dev with API_TOKEN='', an explicit Authorization header must still
    verify agent keys (applying defaults/attribution and returning 401 once revoked), while
    requests with no Authorization header remain anonymous."""
    monkeypatch.setenv("DOMAIN", "localhost")
    monkeypatch.setenv("API_TOKEN", "")
    monkeypatch.setenv("JWT_SECRET", "f3-dev-empty-token-secret-0123456789")
    config.get_settings.cache_clear()
    k = agent_keys.create_key("dev-bot", default_project=project, default_niche="ops")
    from mayinsa.interfaces.http_api import create_app
    try:
        with TestClient(create_app()) as client:
            # No Authorization header -> anonymous local dev works with explicit project.
            assert client.post("/v1/context", json={"project": project}).status_code == 200

            # With agent key -> default_project + default_niche + attribution + last_seen_at.
            auth = {"Authorization": f"Bearer {k['key']}"}
            ctx = client.post("/v1/context", headers=auth, json={})
            assert ctx.status_code == 200 and ctx.json()["scope"]["project"] == project
            w = client.post("/v1/remember", headers=auth, json={
                "type": "idea", "content": "Automate nightly Postgres backups on staging.",
            })
            assert w.status_code == 200
            row = fetch_one("SELECT agent, created_by FROM fg_memories WHERE id = %s",
                            (w.json()["id"],))
            assert row == {"agent": "dev-bot", "created_by": f"agent-key:{k['id']}"}

            # Invalid or revoked bearer header gets 401, never silent anonymous fallback.
            assert client.post("/v1/context", headers={"Authorization": "Bearer bogus"},
                               json={"project": project}).status_code == 401
            agent_keys.revoke_key(k["id"])
            assert client.post("/v1/context", headers=auth, json={"project": project}).status_code == 401
    finally:
        with tx() as cur:
            cur.execute("DELETE FROM fg_agent_keys WHERE id = %s", (k["id"],))
        config.get_settings.cache_clear()


def test_batch_niche_override_mixed_refs_update_forget_and_client_relabeling(app_client, project):
    """Covers niche='/' project-wide override, batch entries[] + anti-spoofing, mixed refs
    (bare #n + UUID + other#n), update/merged_into/forget/search, and User-Agent relabeling."""
    client, user, created_ids = app_client
    other = f"other-{uuid.uuid4().hex[:8]}"
    service.create_project(other)
    with tx() as cur:
        cur.execute("UPDATE fg_projects SET owner_user_id = %s WHERE slug = %s", (user["id"], other))
    other_item = service.remember(project=other, niche=None, type="idea",
                                  content="Other project item for mixed-ref test.")
    with identity.acting_as(identity.Caller(actor=user["email"], user_id=user["id"])):
        k = agent_keys.create_key("fleet-bot", default_project=project, default_niche="support",
                                  actor=user["email"])
    created_ids.append(k["id"])
    auth = {"Authorization": f"Bearer {k['key']}", "User-Agent": "dashboard"}
    try:
        # 1) Batch entries[]: one defaults to support, one overrides to project-wide ('/').
        b = client.post("/v1/remember", headers=auth, json={
            "entries": [
                {"type": "idea", "content": "Support queue triage checklist for tier one."},
                {"type": "idea", "niche": "/",
                 "content": "Company-wide release freeze applies every Friday afternoon."},
            ],
        })
        assert b.status_code == 200, b.text
        r_dept, r_wide = b.json()["results"]
        dept_row = fetch_one(
            "SELECT m.agent, m.client, n.slug AS niche FROM fg_memories m "
            "LEFT JOIN fg_niches n ON n.id = m.niche_id WHERE m.id = %s",
            (r_dept["id"],),
        )
        wide_row = fetch_one(
            "SELECT m.agent, m.client, n.slug AS niche FROM fg_memories m "
            "LEFT JOIN fg_niches n ON n.id = m.niche_id WHERE m.id = %s",
            (r_wide["id"],),
        )
        assert dept_row == {"agent": "fleet-bot", "client": "client-dashboard", "niche": "support"}
        assert wide_row == {"agent": "fleet-bot", "client": "client-dashboard", "niche": None}

        # Spoofing agent or created_by inside batch entries is rejected per entry by name.
        spoof = client.post("/v1/remember", headers=auth, json={
            "entries": [{"type": "idea", "content": "Spoof attempt.", "agent": "other-bot"}],
        })
        assert spoof.status_code == 200
        bad_entry = spoof.json()["results"][0]
        assert bad_entry["status"] == "rejected" and "agent" in (bad_entry["reason"] or "")

        # 2) context(niche='/') overrides pinned default_niche to project-wide.
        ctx_wide = client.post("/v1/context", headers=auth, json={"niche": "/"})
        assert ctx_wide.status_code == 200 and ctx_wide.json()["scope"]["niche"] is None

        # 3) Mixed refs in /v1/get: bare #n resolves in default_project while other project's
        # UUID and qualified ref are NOT narrowed to default_project.
        g = client.post("/v1/get", headers=auth, json={
            "items": [r_dept["item"], other_item.id, f"{other}{other_item.item}"],
        })
        assert g.status_code == 200, g.text
        assert len(g.json()["items"]) == 3 and g.json()["errors"] == []

        # 4) /v1/search, /v1/update, and /v1/forget omit project cleanly.
        s = client.post("/v1/search", headers=auth, json={"query": "triage checklist"})
        assert s.status_code == 200 and len(s.json()["items"]) >= 1
        u = client.post("/v1/update", headers=auth, json={
            "item": r_dept["item"], "status": "active",
        })
        assert u.status_code == 200 and u.json()["status"] == "updated"
        f = client.post("/v1/forget", headers=auth, json={
            "item": r_wide["item"], "reason": "superseded during F3 test",
        })
        assert f.status_code == 200 and f.json()["forgotten"] is True
    finally:
        with tx() as cur:
            cur.execute("DELETE FROM fg_projects WHERE slug = %s", (other,))


def test_archived_project_overlong_niche_and_concurrent_active_key_cap(db, project, monkeypatch):
    """Archived projects and overlong/overdeep departments are refused; concurrent key
    creation strictly honors _MAX_ACTIVE_KEYS via advisory xact lock."""
    from concurrent.futures import ThreadPoolExecutor

    archived = f"arch-{uuid.uuid4().hex[:8]}"
    service.create_project(archived)
    with tx() as cur:
        cur.execute("UPDATE fg_projects SET archived_at = now() WHERE slug = %s", (archived,))
    try:
        with pytest.raises(NotFound):
            agent_keys.create_key("bot", default_project=archived)
        with pytest.raises(InvalidInput):
            agent_keys.create_key("bot", default_project=project,
                                  default_niche="/".join(["seg"] * 10))
        with pytest.raises(InvalidInput):
            agent_keys.create_key("bot", default_project=project,
                                  default_niche="/".join(["a" * 50] * 6))

        # Project-agnostic key with default_niche works on non-global projects.
        agnostic = agent_keys.create_key("agnostic-bot", default_niche="support")
        global_only = agent_keys.create_key("global-bot", default_project="global")
        created = [agnostic["id"], global_only["id"]]
        try:
            assert agent_keys.authenticate(agnostic["key"]).default_project is None
            assert agent_keys.authenticate(agnostic["key"]).default_niche == "support"
            assert agent_keys.authenticate(global_only["key"]).default_project == "global"

            # Lower _MAX_ACTIVE_KEYS to current_active + 1 and race 4 threads.
            current = fetch_one(
                "SELECT count(*) AS n FROM fg_agent_keys WHERE revoked_at IS NULL"
            )["n"]
            monkeypatch.setattr(agent_keys, "_MAX_ACTIVE_KEYS", int(current) + 1)

            def try_create(i: int):
                try:
                    res = agent_keys.create_key(f"race-{i}", default_project=project)
                    return ("ok", res["id"])
                except InvalidInput:
                    return ("cap", None)

            with ThreadPoolExecutor(max_workers=4) as pool:
                outcomes = list(pool.map(try_create, range(4)))
            winners = [kid for status, kid in outcomes if status == "ok"]
            created.extend(winners)
            assert len(winners) == 1
            assert sum(1 for status, _ in outcomes if status == "cap") == 3
        finally:
            with tx() as cur:
                cur.execute("DELETE FROM fg_agent_keys WHERE id = ANY(%s::uuid[])", (created,))
    finally:
        with tx() as cur:
            cur.execute("DELETE FROM fg_projects WHERE slug = %s", (archived,))


def test_public_base_url_normalizes_domain_and_preserves_local_port(monkeypatch):
    """_public_base_url returns https://<normalized domain> in production and preserves the
    request URL (with port) for localhost/loopback dev (including localhost:8080)."""
    from types import SimpleNamespace
    from mayinsa.interfaces import dashboard

    req = SimpleNamespace(base_url="http://127.0.0.1:18766/")
    for local_domain in ("", "localhost", "localhost:8080", "127.0.0.1:8080"):
        monkeypatch.setenv("DOMAIN", local_domain)
        config.get_settings.cache_clear()
        assert dashboard._public_base_url(req) == "http://127.0.0.1:18766"

    monkeypatch.setenv("DOMAIN", "  Mayinsa.COM  ")
    config.get_settings.cache_clear()
    assert dashboard._public_base_url(req) == "https://mayinsa.com"
    monkeypatch.setenv("DOMAIN", "  Mayinsa.COM/  ")
    config.get_settings.cache_clear()
    assert dashboard._public_base_url(req) == "https://mayinsa.com"
    config.get_settings.cache_clear()


def test_oversized_numeric_ref_returns_clean_not_found_not_500(app_client, project):
    """Item numbers beyond Python's 4300-digit int-string cap must fail cleanly as
    not-found rather than raising an unhandled ValueError (HTTP 500)."""
    client, user, created_ids = app_client
    other = f"other-{uuid.uuid4().hex[:8]}"
    service.create_project(other)
    with tx() as cur:
        cur.execute("UPDATE fg_projects SET owner_user_id = %s WHERE slug = %s", (user["id"], other))
    with identity.acting_as(identity.Caller(actor=user["email"], user_id=user["id"])):
        k = agent_keys.create_key("huge-ref-bot", default_project=project, actor=user["email"])
    created_ids.append(k["id"])
    auth = {"Authorization": f"Bearer {k['key']}"}
    huge = "#" + "9" * 5000

    try:
        res = client.post("/v1/get", headers=auth, json={"items": [huge, f"{other}{huge}"]})
        assert res.status_code == 200, res.text
        errs = res.json()["errors"]
        assert len(errs) == 2 and all("no item" in e["error"] for e in errs)

        upd = client.post("/v1/update", headers=auth, json={"item": huge, "content": "nope"})
        assert upd.status_code == 404, upd.text
    finally:
        with tx() as cur:
            cur.execute("DELETE FROM fg_projects WHERE slug = %s", (other,))


def test_delete_cookie_preserves_secure_and_httponly_on_https_domain(db, monkeypatch):
    """Cookie deletion headers on login and logout keep Secure and HttpOnly attributes
    consistent with cookie creation."""
    import re

    from mayinsa.core import accounts
    from mayinsa.interfaces import http_api, oauth

    monkeypatch.setenv("DOMAIN", "mayinsa.example")
    monkeypatch.setenv("API_TOKEN", "f3-cookie-test-secret-0123456789")
    monkeypatch.setenv("JWT_SECRET", "f3-cookie-jwt-secret-0123456789")
    config.get_settings.cache_clear()

    email = f"cookie-{uuid.uuid4().hex[:8]}@example.test"
    pw = "CookieCheckPass123!"
    user = accounts.create_user(email, pw, name="Cookie Test")
    origin = "https://mayinsa.example"
    try:
        with TestClient(http_api.create_app()) as client:
            page = client.get("/login")
            nonce = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
            login_cookie = page.cookies.get(f"{names.APP}_login_csrf")
            login_res = client.post(
                "/login",
                data={"email": email, "password": pw, "csrf": nonce, "mode": "login"},
                headers={"Origin": origin, "Cookie": f"{names.APP}_login_csrf={login_cookie}"},
                follow_redirects=False,
            )
            assert login_res.status_code == 303
            set_cookies = login_res.headers.get_list("set-cookie")
            del_csrf = [c for c in set_cookies if c.startswith(f"{names.APP}_login_csrf=")]
            assert del_csrf and "httponly" in del_csrf[0].lower() and "secure" in del_csrf[0].lower()

            sess = [c for c in set_cookies if c.startswith(f"{oauth._SESSION_COOKIE}=")][0]
            sess_val = sess.split(";", 1)[0].split("=", 1)[1]
            boot = client.get("/app/api/bootstrap",
                              headers={"Cookie": f"{oauth._SESSION_COOKIE}={sess_val}"})
            assert boot.status_code == 200
            csrf_tok = boot.json()["csrf"]
            out = client.post(
                "/app/api/logout",
                headers={
                    "Origin": origin,
                    "X-CSRF-Token": csrf_tok,
                    "Cookie": f"{oauth._SESSION_COOKIE}={sess_val}",
                },
                follow_redirects=False,
            )
            assert out.status_code == 303
            del_sess = [c for c in out.headers.get_list("set-cookie")
                        if c.startswith(f"{oauth._SESSION_COOKIE}=")]
            assert del_sess and "httponly" in del_sess[0].lower() and "secure" in del_sess[0].lower()
    finally:
        with tx() as cur:
            cur.execute("DELETE FROM fg_users WHERE id = %s", (user["id"],))
        config.get_settings.cache_clear()


