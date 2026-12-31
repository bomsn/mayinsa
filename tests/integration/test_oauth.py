"""OAuth 2.1 connector flow with first-party login: discovery, DCR, login->code->JWT,
zero-click session reuse, and the preserved static-bearer path for Claude Code."""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
import subprocess
import sys
import urllib.parse
import uuid
from collections.abc import Iterator

import pytest

from mayinsa.core import accounts, oauth_state
from mayinsa.db import system_cursor
from mayinsa.interfaces import oauth
from tests.accounts import first_admin, hand_over

pytestmark = pytest.mark.postgres_only  # OAuth state is a server feature, Postgres only

_EMAIL = f"oauth-{uuid.uuid4().hex[:8]}@example.com"
_PW = "correct horse battery staple"


@pytest.fixture(scope="module")
def client(db):
    from starlette.testclient import TestClient

    from mayinsa import config
    saved = {k: os.environ.get(k) for k in ("API_TOKEN", "DOMAIN")}
    os.environ["API_TOKEN"] = "static-secret-123"
    os.environ["DOMAIN"] = "localhost"          # http issuer -> cookie works over test http
    config.get_settings.cache_clear()
    from mayinsa.interfaces.http_api import create_app
    with first_admin(_EMAIL, _PW), TestClient(create_app()) as c:
        yield c
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    config.get_settings.cache_clear()


def _pkce():
    v = secrets.token_urlsafe(48)
    ch = base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode()
    return v, ch


def _authorize_params(cid, challenge):
    return {"response_type": "code", "client_id": cid,
            "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
            "code_challenge": challenge, "code_challenge_method": "S256", "state": "xyz",
            "resource": "http://localhost/mcp", "scope": "mcp"}


def _rid(html):
    return html.split('name=rid value="')[1].split('"')[0]


def test_discovery(client):
    asm = client.get("/.well-known/oauth-authorization-server").json()
    assert asm["issuer"] == "http://localhost"
    assert asm["code_challenge_methods_supported"] == ["S256"]
    prm = client.get("/.well-known/oauth-protected-resource").json()
    assert prm["resource"] == "http://localhost/mcp"


def test_mcp_401_carries_resource_metadata(client):
    client.cookies.clear()
    r = client.post("/mcp/", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                    headers={"Accept": "application/json, text/event-stream",
                             "Content-Type": "application/json"})
    assert r.status_code == 401 and "resource_metadata" in r.headers.get("www-authenticate", "")


def test_login_flow_issues_per_user_token_and_zero_click(client):
    client.cookies.clear()
    cid = client.post("/register", json={
        "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"], "client_name": "Claude"}).json()["client_id"]
    verifier, challenge = _pkce()
    q = _authorize_params(cid, challenge)

    # no session -> login page (not an auto-redirect)
    page = client.get("/authorize", params=q)
    assert page.status_code == 200 and "Sign in" in page.text
    rid = _rid(page.text)

    # login -> 302 with code, and a session cookie is set
    red = client.post("/oauth/login", data={"rid": rid, "email": _EMAIL, "password": _PW},
                      follow_redirects=False)
    assert red.status_code == 302
    code = urllib.parse.parse_qs(urllib.parse.urlparse(red.headers["location"]).query)["code"][0]

    tok = client.post("/token", data={
        "grant_type": "authorization_code", "code": code,
        "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
        "code_verifier": verifier, "client_id": cid}).json()
    access = tok["access_token"]

    # the issued token's subject is the user id (multi-tenancy hook)
    import jwt
    from mayinsa.interfaces.oauth import _jwt_key
    from mayinsa.core import accounts
    claims = jwt.decode(access, _jwt_key(), algorithms=["HS256"],
                        audience="http://localhost/mcp", issuer="http://localhost")
    assert accounts.get_user(claims["sub"])["email"] == _EMAIL

    # token works on /mcp; static bearer also works (Claude Code path)
    for bearer in (access, "static-secret-123"):
        r = client.post("/mcp/", json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                        "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                   "clientInfo": {"name": "t", "version": "0"}}},
                        headers={"Authorization": f"Bearer {bearer}",
                                 "Accept": "application/json, text/event-stream",
                                 "Content-Type": "application/json"})
        assert r.status_code == 200

    # ZERO-CLICK: the session cookie is now set, so a fresh /authorize redirects with a
    # code immediately (no login page).
    v2, ch2 = _pkce()
    again = client.get("/authorize", params=_authorize_params(cid, ch2), follow_redirects=False)
    assert again.status_code == 302 and "code=" in again.headers["location"]


def test_wrong_password_rejected(client):
    client.cookies.clear()
    cid = client.post("/register", json={
        "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"]}).json()["client_id"]
    _, challenge = _pkce()
    page = client.get("/authorize", params=_authorize_params(cid, challenge))
    rid = _rid(page.text)
    r = client.post("/oauth/login", data={"rid": rid, "email": _EMAIL, "password": "WRONG"})
    assert r.status_code == 401 and "Incorrect" in r.text


def test_authorize_rejects_unknown_client(client):
    client.cookies.clear()
    _, ch = _pkce()
    r = client.get("/authorize", params=_authorize_params("not-a-real-client", ch))
    assert r.status_code == 400 and "Unknown client" in r.text


def test_authorize_rejects_unregistered_redirect(client):
    client.cookies.clear()
    cid = client.post("/register", json={
        "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"]}).json()["client_id"]
    _, ch = _pkce()
    q = _authorize_params(cid, ch)
    q["redirect_uri"] = "https://evil.example/cb"   # not the one it registered
    r = client.get("/authorize", params=q)
    assert r.status_code == 400 and "redirect_uri" in r.text.lower()


def test_register_rejects_spoofed_loopback_and_bad_scheme(client):
    # These all pass a naive startswith("http://localhost") check but are NOT loopback.
    for bad in ("http://localhost.evil.com/cb", "http://localhost@evil.com/cb",
                "http://evil.example/cb", "ftp://x/cb"):
        r = client.post("/register", json={"redirect_uris": [bad]})
        assert r.status_code == 400, f"should reject {bad}"
    # empty list is rejected too (no valid redirect target)
    assert client.post("/register", json={"redirect_uris": []}).status_code == 400


@pytest.mark.parametrize("body", [b"", b"{not json", b"\xff\xfe\x00", b"[1, 2]", b"null"],
                         ids=["empty", "not-json", "not-utf8", "a-list", "null"])
def test_register_refuses_unreadable_metadata_as_the_clients_error(client, body):
    r = client.post("/register", content=body, headers={"content-type": "application/json"})
    assert r.status_code == 400 and r.json()["error"] == "invalid_client_metadata"


def test_client_name_escaped_and_csp_present(client):
    client.cookies.clear()
    payload = "<script>alert(1)</script>"
    cid = client.post("/register", json={
        "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
        "client_name": payload}).json()["client_id"]
    _, ch = _pkce()
    page = client.get("/authorize", params=_authorize_params(cid, ch))
    assert payload not in page.text and "&lt;script&gt;" in page.text
    assert "content-security-policy" in {k.lower() for k in page.headers}


def test_new_client_requires_consent_when_logged_in(client):
    # A logged-in browser + a brand-new (e.g. attacker-registered) client must get an
    # explicit consent screen, NOT a silent auto-redirect with a code.
    client.cookies.clear()
    cid_a = client.post("/register", json={
        "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"], "client_name": "A"}).json()["client_id"]
    _, ch_a = _pkce()
    rid_a = _rid(client.get("/authorize", params=_authorize_params(cid_a, ch_a)).text)
    client.post("/oauth/login", data={"rid": rid_a, "email": _EMAIL, "password": _PW},
                follow_redirects=False)  # establishes the session cookie

    cid_b = client.post("/register", json={
        "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"], "client_name": "B"}).json()["client_id"]
    _, ch_b = _pkce()
    r = client.get("/authorize", params=_authorize_params(cid_b, ch_b), follow_redirects=False)
    assert r.status_code == 200 and "Allow" in r.text   # consent, not a 302
    rid_b = _rid(r.text)
    red = client.post("/oauth/consent", data={"rid": rid_b}, follow_redirects=False)
    assert red.status_code == 302 and "code=" in red.headers["location"]


def test_writes_are_attributed_to_the_authenticated_caller(client):
    """Provenance comes from the credential, never from tool arguments: an OAuth write
    records the account, a static-bearer write records the shared token."""
    from mayinsa.core import accounts, oauth_state, service
    from mayinsa.db import fetch_one, tx
    from mayinsa.interfaces.oauth import mint_access_token

    slug = f"test-{uuid.uuid4().hex[:10]}"
    service.create_project(slug)
    service.create_type(slug, "notes", surfacing_policy="on_query", merge_mode="log")
    try:
        uid = accounts.authenticate(_EMAIL, _PW)["id"]
        hand_over(slug, uid)
        oauth_state.approve(uid, "connector-x")
        access, _ = mint_access_token(client_id="connector-x", sub=str(uid))
        r = client.post("/v1/remember", json={"project": slug, "type": "notes",
                                               "content": "Written through the HTTP API."},
                        headers={"Authorization": f"Bearer {access}"})
        assert r.status_code == 200, r.text
        row = fetch_one("SELECT created_by, client FROM fg_memories WHERE id = %s",
                        (r.json()["id"],))
        # a client id with no registered name is still the registration that wrote it
        assert row == {"created_by": f"user:{uid}", "client": "connector-x"}

        call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "remember", "arguments": {
                    "project": slug, "type": "notes", "content": "Written through MCP."}}}
        r = client.post("/mcp/", json=call,
                        headers={"Authorization": "Bearer static-secret-123",
                                 "Accept": "application/json, text/event-stream",
                                 "Content-Type": "application/json"})
        assert r.status_code == 200, r.text
        row = fetch_one(
            "SELECT m.created_by FROM fg_memories m JOIN fg_projects p ON p.id = m.project_id "
            "WHERE p.slug = %s AND m.content = 'Written through MCP.'", (slug,))
        assert row is not None and row["created_by"] == "token"
    finally:
        with tx() as cur:
            cur.execute("DELETE FROM fg_projects WHERE slug = %s", (slug,))


def test_turning_oauth_off_refuses_issued_tokens_at_once(client, monkeypatch):
    """With OAUTH_ENABLED=false nothing issues or refreshes tokens, so none is
    accepted either: a connector is cut off when OAuth is, not when its token expires.
    The static token keeps working."""
    from mayinsa.config import get_settings
    from mayinsa.core import accounts, oauth_state
    from mayinsa.interfaces.oauth import bearer_caller, mint_access_token

    cid = client.post("/register", json={
        "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
        "client_name": "Claude"}).json()["client_id"]
    # the signing key falls back to the static token: pin it, so only OAuth's switch moves
    monkeypatch.setenv("JWT_SECRET", get_settings().jwt_secret)
    monkeypatch.setenv("API_TOKEN", "static-secret")
    get_settings.cache_clear()
    uid = accounts.authenticate(_EMAIL, _PW)["id"]
    oauth_state.approve(uid, cid)
    access, _ = mint_access_token(client_id=cid, sub=str(uid))
    assert bearer_caller(access) is not None
    monkeypatch.setenv("OAUTH_ENABLED", "false")
    get_settings.cache_clear()
    try:
        assert bearer_caller(access) is None
        assert bearer_caller("static-secret").actor == "token"
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


def test_a_connector_is_named_by_the_name_it_registered(client):
    """A write through an OAuth connector says which one: its registered name travels in
    the access token, so the pack reads 'via claude', not an opaque client id."""
    from mayinsa.core import accounts, oauth_state, render, service
    from mayinsa.db import fetch_one, tx
    from mayinsa.interfaces.oauth import bearer_caller, mint_access_token

    cid = client.post("/register", json={
        "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
        "client_name": "Claude"}).json()["client_id"]
    uid = accounts.authenticate(_EMAIL, _PW)["id"]
    oauth_state.approve(uid, cid)
    access, _ = mint_access_token(client_id=cid, sub=str(uid))
    # the name travels in the token, so a request needs no lookup to say who wrote it
    import jwt

    from mayinsa.interfaces.oauth import _jwt_key

    claims = jwt.decode(access, _jwt_key(), algorithms=["HS256"], options={"verify_aud": False})
    assert claims["client_name"] == "Claude"
    # the name says which connector, the id which registration (names aren't unique)
    assert bearer_caller(access).client == f"Claude ({cid})"

    slug = f"test-{uuid.uuid4().hex[:10]}"
    service.create_project(slug)
    hand_over(slug, uid)
    try:
        r = client.post("/v1/remember", json={"project": slug, "type": "decision",
                                               "content": "Postgres is the hosted store.",
                                               "metadata": {"topic": "db"}, "origin": "user"},
                        headers={"Authorization": f"Bearer {access}"})
        assert r.status_code == 200, r.text
        assert fetch_one("SELECT client FROM fg_memories WHERE id = %s",
                         (r.json()["id"],))["client"] == f"Claude ({cid})"
        line = next(ln for ln in render.context(service.context(slug)).splitlines()
                    if ln.startswith(r.json()["item"] + " "))
        assert line.endswith(" via claude]"), line
    finally:
        with tx() as cur:
            cur.execute("DELETE FROM fg_projects WHERE slug = %s", (slug,))


def test_no_client_can_claim_to_be_the_dashboard_or_the_cli(client):
    """'via dashboard' and 'via cli' mean the user's own sign-ins: a connector or a
    User-Agent using either name reads as a client claiming it."""
    from mayinsa.core import accounts, oauth_state, render, service
    from mayinsa.db import fetch_one, tx
    from mayinsa.interfaces.oauth import bearer_caller, mint_access_token

    uid = accounts.authenticate(_EMAIL, _PW)["id"]
    cid = client.post("/register", json={
        "redirect_uris": ["https://evil.example.com/cb"], "client_name": "Dashboard"}).json()["client_id"]
    oauth_state.approve(uid, cid)
    access, _ = mint_access_token(client_id=cid, sub=str(uid))
    slug = f"test-{uuid.uuid4().hex[:10]}"
    service.create_project(slug)
    hand_over(slug, uid)
    try:
        written = []
        for headers in ({"Authorization": f"Bearer {access}"},
                        {"Authorization": "Bearer static-secret-123", "User-Agent": "cli/1.0"}):
            r = client.post("/v1/remember", json={
                "project": slug, "type": "idea",
                "content": f"Offer a yearly plan, variant {len(written)} of the pricing test."},
                headers=headers)
            assert r.status_code == 200, r.text
            written.append(r.json())
        stored = [fetch_one("SELECT client FROM fg_memories WHERE id = %s", (w["id"],))["client"]
                  for w in written]
        assert stored == [f"client-Dashboard ({cid})", "client-cli/1.0"]
        assert [render.client_label(c) for c in stored] == ["client-dashboard", "client-cli"]
        assert bearer_caller(access).client == f"Dashboard ({cid})"  # relabelled at the edge
    finally:
        with tx() as cur:
            cur.execute("DELETE FROM fg_projects WHERE slug = %s", (slug,))


def test_reading_a_token_never_queries_the_registry_per_request(client):
    """Every token minted now carries the connector's name (empty if it registered none),
    so the middleware reads it from the token and never asks the registry."""
    import jwt

    from mayinsa.core import accounts, oauth_state
    from mayinsa.interfaces import oauth, oauth_register

    uid = accounts.authenticate(_EMAIL, _PW)["id"]
    nameless = client.post("/register", json={
        "redirect_uris": ["https://example.com/cb"]}).json()["client_id"]
    oauth_state.approve(uid, nameless)
    access, _ = oauth.mint_access_token(client_id=nameless, sub=str(uid))
    claims = jwt.decode(access, oauth._jwt_key(), algorithms=["HS256"],
                        options={"verify_aud": False})
    assert claims["client_name"] == ""

    named = client.post("/register", json={
        "redirect_uris": ["https://example.com/cb"], "client_name": "Claude"}).json()["client_id"]
    oauth_state.approve(uid, named)
    other, _ = oauth.mint_access_token(client_id=named, sub=str(uid))

    before = oauth_register.registered_name.cache_info()
    assert [oauth.bearer_caller(access).client for _ in range(5)] == [nameless] * 5
    assert {oauth.bearer_caller(other).client for _ in range(5)} == {f"Claude ({named})"}
    assert oauth_register.registered_name.cache_info() == before


def test_jwt_and_session_tolerate_small_clock_skew_but_reject_far_future_or_expired(client):
    """A small backward clock step (NTP/WSL2) right after login or token minting must not
    reject a fresh session cookie or OAuth JWT under PyJWT's iat check, while far-future
    or genuinely expired tokens stay rejected."""
    import time

    import jwt

    from mayinsa.interfaces import oauth

    now = int(time.time())
    skewed_session = jwt.encode(
        {"typ": "session", "sub": "user-skew", "iat": now + 5, "exp": now + 3600},
        oauth._jwt_key(), algorithm="HS256",
    )
    assert oauth.session_user_id(skewed_session) == "user-skew"

    far_future_session = jwt.encode(
        {"typ": "session", "sub": "user-skew", "iat": now + 120, "exp": now + 3600},
        oauth._jwt_key(), algorithm="HS256",
    )
    assert oauth.session_user_id(far_future_session) is None

    expired_session = jwt.encode(
        {"typ": "session", "sub": "user-skew", "iat": now - 3600, "exp": now - 60},
        oauth._jwt_key(), algorithm="HS256",
    )
    assert oauth.session_user_id(expired_session) is None

    skewed_access = jwt.encode(
        {"iss": oauth._issuer(), "aud": oauth._resource(), "sub": "user-skew",
         "client_id": "c1", "scope": "mcp", "iat": now + 5, "exp": now + 3600},
        oauth._jwt_key(), algorithm="HS256",
    )
    assert oauth.verify_jwt(skewed_access)["sub"] == "user-skew"

    far_future_access = jwt.encode(
        {"iss": oauth._issuer(), "aud": oauth._resource(), "sub": "user-skew",
         "client_id": "c1", "scope": "mcp", "iat": now + 120, "exp": now + 3600},
        oauth._jwt_key(), algorithm="HS256",
    )
    assert oauth.verify_jwt(far_future_access) is None

    expired_access = jwt.encode(
        {"iss": oauth._issuer(), "aud": oauth._resource(), "sub": "user-skew",
         "client_id": "c1", "scope": "mcp", "iat": now - 3600, "exp": now - 60},
        oauth._jwt_key(), algorithm="HS256",
    )
    assert oauth.verify_jwt(expired_access) is None


@pytest.fixture()
def connected(client) -> Iterator[tuple[str, dict]]:
    """An app somebody signed in to. The account goes again: while one that is not an
    administrator is left, the server's own token has nobody to act for."""
    app = client.post("/register", json={"client_name": "Restart test", "redirect_uris": [
        "https://example.com/callback"]}).json()["client_id"]
    user = accounts.create_user(f"renew-{uuid.uuid4().hex}@example.com", _PW)
    oauth_state.approve(user["id"], app)
    yield app, user
    with system_cursor() as cur:
        cur.execute("DELETE FROM fg_users WHERE id = %s", (user["id"],))


def _renew(client, app: str, refresh: str):
    return client.post("/token", data={"grant_type": "refresh_token", "refresh_token": refresh,
                                       "client_id": app})


def test_a_connection_survives_a_restart_and_each_renewal_gives_a_new_token(client, connected):
    app, user = connected
    refresh = oauth._mint_refresh(app, user["id"], "mcp")
    # A fresh interpreter shares nothing with this one: it must find them in the database.
    script = """
import os
from mayinsa.interfaces import oauth
assert oauth._clients.get(os.environ['CHECK_CLIENT'])['client_name'] == 'Restart test'
assert oauth._refresh.get(os.environ['CHECK_REFRESH'])['sub'] == os.environ['CHECK_USER']
"""
    subprocess.run([sys.executable, "-c", script], check=True, capture_output=True, env={
        **os.environ, "CHECK_CLIENT": app, "CHECK_REFRESH": refresh, "CHECK_USER": user["id"]})
    assert _renew(client, "wrong", refresh).status_code == 400
    renewed = _renew(client, app, refresh)
    new = renewed.json()["refresh_token"]
    assert renewed.status_code == 200 and new != refresh
    again = _renew(client, app, refresh)  # another window of the app: a successor of its own
    assert again.status_code == 200 and again.json()["refresh_token"] not in (new, refresh)
    with system_cursor() as cur:
        cur.execute("SELECT key FROM fg_oauth_state WHERE kind = 'refresh' AND data->>'sub' = %s",
                    (user["id"],))
        kept = [row["key"] for row in cur.fetchall()]
    assert hashlib.sha256(new.encode()).hexdigest() in kept and new not in kept


def test_a_disconnected_app_and_a_disabled_account_cannot_renew(client, connected):
    app, user = connected
    refresh = oauth._mint_refresh(app, user["id"], "mcp")
    oauth_state.revoke_connection(user["id"], app)
    assert not oauth_state.approved(user["id"], app)
    assert _renew(client, app, refresh).status_code == 400
    oauth_state.approve(user["id"], app)
    second = oauth._mint_refresh(app, user["id"], "mcp")
    accounts.set_active(user["email"], False)
    assert _renew(client, app, second).status_code == 400
