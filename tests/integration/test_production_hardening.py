"""Production readiness hardening regression tests: session_version revocation,
RLS fail-closed guards, OAuth strictness, white-screen elimination on auth routes,
batched taxonomy / streamed export, Redis ratelimit safety, and SMTP mailer hygiene.
"""

from __future__ import annotations

import base64
import hashlib
import re
import uuid

import pytest
from starlette.testclient import TestClient

from mayinsa import config, identity, ratelimit
from mayinsa.core import accounts, agent_keys, mailer, oauth_state, service
from mayinsa.core.errors import InvalidInput
from mayinsa.db import fetch_one, system_tx

pytestmark = pytest.mark.postgres_only


def _pkce_pair() -> tuple[str, str]:
    verifier = "verifier-" + uuid.uuid4().hex + "-padding-to-meet-length"
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def test_session_version_invalidates_cookies_and_oauth_tokens(db, monkeypatch):
    monkeypatch.setenv("DOMAIN", "localhost")
    monkeypatch.setenv("API_TOKEN", "hardening-tok")
    monkeypatch.setenv("JWT_SECRET", "hardening-jwt-secret-key")
    config.get_settings.cache_clear()

    email = f"sv-{uuid.uuid4().hex}@example.com"
    pw1 = "InitialStrongPass99!"
    pw2 = "RotatedStrongPass88!"
    user = accounts.create_user(email, pw1, email_verified=True)
    service.provision_workspace(user["id"])

    from mayinsa.interfaces import oauth
    from mayinsa.interfaces.http_api import create_app

    try:
        with TestClient(create_app()) as client:
            cid = client.post("/register", json={
                "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
                "client_name": "Claude",
            }).json()["client_id"]
            oauth_state.approve(user["id"], cid)

            # Sign in through dashboard -> session cookie with sv=1
            lp = client.get("/login")
            csrf = re.search(r'name="csrf" value="([^"]+)"', lp.text).group(1)
            r_login = client.post(
                "/login",
                data={"email": email, "password": pw1, "csrf": csrf, "mode": "login"},
                follow_redirects=False,
            )
            assert r_login.status_code == 303
            assert client.get("/app/api/bootstrap").status_code == 200

            # Mint OAuth access token at sv=1
            access_v1, _ = oauth.mint_access_token(cid, user["id"], session_version=1)
            assert oauth.bearer_caller(access_v1) is not None

            # Password change bumps session_version -> both browser session and OAuth JWT die immediately
            accounts.set_password(email, pw2)
            assert client.get("/app/api/bootstrap").status_code == 401
            assert oauth.bearer_caller(access_v1) is None

            # Re-login gets sv=2
            client.cookies.clear()
            lp2 = client.get("/login")
            csrf2 = re.search(r'name="csrf" value="([^"]+)"', lp2.text).group(1)
            r_login2 = client.post(
                "/login",
                data={"email": email, "password": pw2, "csrf": csrf2, "mode": "login"},
                follow_redirects=False,
            )
            assert r_login2.status_code == 303
            assert client.get("/app/api/bootstrap").status_code == 200

            access_v2, _ = oauth.mint_access_token(cid, user["id"], session_version=2)
            assert oauth.bearer_caller(access_v2) is not None

            # Deactivating account invalidates both immediately
            accounts.set_active(email, False)
            assert client.get("/app/api/bootstrap").status_code == 401
            assert oauth.bearer_caller(access_v2) is None
    finally:
        with system_tx() as cur:
            cur.execute("DELETE FROM fg_users WHERE id = %s", (user["id"],))
        config.get_settings.cache_clear()


def test_unlinked_agent_key_and_unscoped_api_token_fail_closed_with_users(db, monkeypatch):
    monkeypatch.setenv("DOMAIN", "localhost")
    monkeypatch.setenv("API_TOKEN", "shared-op-secret")
    monkeypatch.setenv("JWT_SECRET", "hardening-jwt-2")
    monkeypatch.delenv("OPERATOR_USER_ID", raising=False)
    config.get_settings.cache_clear()

    email_a = f"op-a-{uuid.uuid4().hex}@example.com"
    email_b = f"op-b-{uuid.uuid4().hex}@example.com"
    u_a = accounts.create_user(email_a, "StrongPassOne11!", email_verified=True)
    u_b = None
    unlinked_row = None
    from mayinsa.interfaces import oauth

    try:
        u_b = accounts.create_user(email_b, "StrongPassTwo22!", email_verified=True)
        unlinked_row = agent_keys.create_key("unlinked-bot")
        raw_unlinked = unlinked_row["key"]
        # Both users are non-operators (`>= 2` users in fg_users, neither designated operator).
        assert oauth.bearer_caller("shared-op-secret") is None
        # Legacy key with owner_user_id=NULL is rejected once fg_users is populated.
        assert agent_keys.authenticate(raw_unlinked) is None
    finally:
        with system_tx() as cur:
            if unlinked_row is not None:
                cur.execute("DELETE FROM fg_agent_keys WHERE id = %s", (unlinked_row["id"],))
            ids = [u["id"] for u in (u_a, u_b) if u is not None]
            if ids:
                cur.execute("DELETE FROM fg_users WHERE id = ANY(%s::uuid[])", (ids,))
        config.get_settings.cache_clear()


def test_rls_oldest_xact_start_and_fail_closed_role_guard(db):
    from mayinsa import db as db_mod

    # Under tenant RLS (mayinsa_rls), fg_oldest_xact_start() is SECURITY DEFINER and returns a timestamp.
    uid = accounts.create_user(f"rls-{uuid.uuid4().hex}@example.com", "StrongRlsPass99!",
                               email_verified=True)["id"]
    try:
        with identity.acting_as(identity.Caller(actor="test", user_id=uid)):
            ts = fetch_one("SELECT fg_oldest_xact_start() AS ts")["ts"]
            assert ts is not None

        # _apply_rls refuses to silently proceed if mayinsa_rls role does not exist.
        class _FakeCur:
            def execute(self, *_args, **_kwargs):
                pass

            def fetchone(self):
                return {"ok": False}

        with pytest.raises(RuntimeError, match="mayinsa_rls"):
            db_mod._apply_rls(object(), _FakeCur(), uid)
    finally:
        with system_tx() as cur:
            cur.execute("DELETE FROM fg_users WHERE id = %s", (uid,))


def test_auth_routes_no_double_limit_dark_429_and_html_errors(db, monkeypatch):
    monkeypatch.setenv("DOMAIN", "localhost")
    monkeypatch.setenv("API_TOKEN", "auth-html-tok")
    monkeypatch.setenv("JWT_SECRET", "auth-html-jwt")
    monkeypatch.setenv("OPEN_SIGNUP", "true")
    config.get_settings.cache_clear()

    from mayinsa.interfaces import dashboard, http_api
    from mayinsa.interfaces.http_api import create_app

    ip_calls: list[str] = []
    auth_calls: list[str] = []
    monkeypatch.setattr(http_api, "allow_ip", lambda ip: (ip_calls.append(ip), True)[1])
    monkeypatch.setattr(dashboard, "allow_ip", lambda ip: (ip_calls.append(ip), True)[1])
    monkeypatch.setattr(http_api, "allow_auth_ip", lambda ip: (auth_calls.append(ip), True)[1])

    try:
        with TestClient(create_app()) as client:
            # 1) GET /login?mode=signup triggers allow_ip ONCE and NEVER strict allow_auth_ip
            ip_calls.clear()
            auth_calls.clear()
            r_get = client.get("/login?mode=signup")
            assert r_get.status_code == 200
            assert len(ip_calls) == 1
            assert auth_calls == []
            assert "Create your account" in r_get.text
            assert 'action="/login?mode=signup"' in r_get.text
            assert "At least 8 characters" in r_get.text

            # Multi-tab CSRF cookie reuse on subsequent GET preserves nonce
            nonce1 = re.search(r'name="csrf" value="([^"]+)"', r_get.text).group(1)
            r_get2 = client.get("/login")
            nonce2 = re.search(r'name="csrf" value="([^"]+)"', r_get2.text).group(1)
            assert nonce1 == nonce2

            # 2) GET /signup without rid redirects to /login?mode=signup
            r_signup = client.get("/signup", follow_redirects=False)
            assert r_signup.status_code == 302
            assert r_signup.headers["location"] == "/login?mode=signup"

            # 3) Missing form fields on POST /login render styled dark HTML 400 (no raw JSON 422)
            r_missing = client.post("/login", data={"email": "", "password": "", "csrf": nonce1, "mode": "login"})
            assert r_missing.status_code == 400
            assert "text/html" in r_missing.headers["content-type"]
            assert "Enter your email and password." in r_missing.text

            # 4) OPEN_SIGNUP=false on POST /login?mode=signup returns styled dark HTML 403
            monkeypatch.setenv("OPEN_SIGNUP", "false")
            config.get_settings.cache_clear()
            r_closed = client.post(
                "/login",
                data={"email": "want@example.com", "password": "Password123!", "csrf": nonce1, "mode": "signup"},
            )
            assert r_closed.status_code == 403
            assert "text/html" in r_closed.headers["content-type"]
            assert "Account creation is closed." in r_closed.text

            # 5) Raw HTML templates under /assets/ return 404; static CSS gets cache + security headers
            for tmpl in ("login.html", "auth_flow.html", "dashboard.html"):
                assert client.get(f"/assets/{tmpl}").status_code == 404
            css = client.get("/assets/style.css?v=test123")
            assert css.status_code == 200
            assert "immutable" in css.headers["cache-control"]
            assert css.headers["x-content-type-options"] == "nosniff"
            assert css.headers["x-frame-options"] == "DENY"

            # 6) Rate-limited GET /login returns styled dark HTML 429, never white-screen JSON
            monkeypatch.setattr(http_api, "allow_ip", lambda _ip: False)
            r_429 = client.get("/login?mode=signup", headers={"Accept": "text/html"})
            assert r_429.status_code == 429
            assert "text/html" in r_429.headers["content-type"]
            assert "#0c0c0e" in r_429.text
            assert r_429.headers["retry-after"] == "60"
    finally:
        config.get_settings.cache_clear()


def test_batched_taxonomy_streamed_export_and_json_logout(db, monkeypatch):
    monkeypatch.setenv("DOMAIN", "localhost")
    monkeypatch.setenv("API_TOKEN", "dash-batch-tok")
    monkeypatch.setenv("JWT_SECRET", "dash-batch-jwt")
    config.get_settings.cache_clear()

    email = f"batch-{uuid.uuid4().hex}@example.com"
    pw = "BatchPassStrong11!"
    user = accounts.create_user(email, pw, email_verified=True)
    from mayinsa.interfaces.http_api import create_app

    try:
        service.provision_workspace(user["id"])

        proj_a_title = f"Alpha Batch {uuid.uuid4().hex[:6]}"
        proj_b_title = f"Beta Batch {uuid.uuid4().hex[:6]}"
        proj_a_slug = proj_a_title.lower().replace(" ", "-")
        proj_b_slug = proj_b_title.lower().replace(" ", "-")
        with identity.acting_as(identity.Caller(actor=email, user_id=user["id"], client="dashboard")):
            service.create_library_project(proj_a_title, "first", "default")
            service.create_library_project(proj_b_title, "second", "default")
            service.remember(project=proj_a_slug, type="decision", content="Use batched taxonomy.",
                             niche=None, origin="user", source="dashboard", created_by=email,
                             metadata={"topic": "api"})

        with TestClient(create_app()) as client:
            lp = client.get("/login")
            csrf = re.search(r'name="csrf" value="([^"]+)"', lp.text).group(1)
            assert client.post(
                "/login",
                data={"email": email, "password": pw, "csrf": csrf, "mode": "login"},
                follow_redirects=False,
            ).status_code == 303

            boot = client.get("/app/api/bootstrap").json()
            api_csrf = boot["csrf"]

            tax = client.get("/app/api/taxonomy")
            assert tax.status_code == 200
            projects_map = tax.json()["projects"]
            assert proj_a_slug in projects_map and proj_b_slug in projects_map
            assert projects_map[proj_a_slug]["types"] and projects_map[proj_b_slug]["types"]

            exp = client.get("/app/api/account/export")
            assert exp.status_code == 200
            assert "application/x-ndjson" in exp.headers["content-type"]
            assert "mayinsa-export.jsonl" in exp.headers["content-disposition"]
            assert "Use batched taxonomy." in exp.text

            out_json = client.post(
                "/app/api/logout",
                headers={"X-CSRF-Token": api_csrf, "Accept": "application/json"},
                follow_redirects=False,
            )
            assert out_json.status_code == 200 and out_json.json() == {"ok": True}
    finally:
        with system_tx() as cur:
            cur.execute("DELETE FROM fg_users WHERE id = %s", (user["id"],))
        config.get_settings.cache_clear()


def test_oauth_token_redirect_uri_no_store_state_escape_and_same_origin(db, monkeypatch):
    monkeypatch.setenv("DOMAIN", "localhost")
    monkeypatch.setenv("API_TOKEN", "oauth-hard-tok")
    monkeypatch.setenv("JWT_SECRET", "oauth-hard-jwt")
    config.get_settings.cache_clear()

    email = f"ohard-{uuid.uuid4().hex}@example.com"
    pw = "OAuthHardPass99!"
    user = accounts.create_user(email, pw, email_verified=True)
    from mayinsa.interfaces.http_api import create_app

    try:
        service.provision_workspace(user["id"])
        with TestClient(create_app(), base_url="http://localhost") as client:
            cid = client.post("/register", json={
                "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
                "client_name": "Claude",
            }).json()["client_id"]
            verifier, challenge = _pkce_pair()

            # Reject CR/LF header injection in state
            r_crlf = client.get("/authorize", params={
                "client_id": cid, "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
                "response_type": "code", "code_challenge": challenge,
                "code_challenge_method": "S256", "state": "ok\r\nevil: 1",
            })
            assert r_crlf.status_code == 400

            page = client.get("/authorize", params={
                "client_id": cid, "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
                "response_type": "code", "code_challenge": challenge,
                "code_challenge_method": "S256", "state": "a&b=1",
            })
            assert page.status_code == 200 and "#0c0c0e" in page.text
            rid = re.search(r'name=rid value="([^"]+)"', page.text).group(1)

            # Cross-origin POST to /oauth/login is blocked with 403
            r_cross = client.post(
                "/oauth/login",
                data={"rid": rid, "email": email, "password": pw},
                headers={"Origin": "https://evil.example"},
            )
            assert r_cross.status_code == 403

            r_ok = client.post(
                "/oauth/login",
                data={"rid": rid, "email": email, "password": pw},
                follow_redirects=False,
            )
            assert r_ok.status_code == 302
            loc = r_ok.headers["location"]
            assert "state=a%26b%3D1" in loc
            code = re.search(r"code=([^&]+)", loc).group(1)

            # Missing redirect_uri on /token when redirect_uri was bound in /authorize fails (OAuth 2.1)
            r_missing_redir = client.post("/token", data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": cid,
                "code_verifier": verifier,
            })
            assert r_missing_redir.status_code == 400
            assert r_missing_redir.headers.get("cache-control") == "no-store"
    finally:
        with system_tx() as cur:
            cur.execute("DELETE FROM fg_users WHERE id = %s", (user["id"],))
        config.get_settings.cache_clear()


def test_ratelimit_zero_general_keeps_auth_ip_and_circuit_breaker(monkeypatch):
    class _CountingRedis:
        def __init__(self):
            self.counts: dict[str, int] = {}
            self.eval_calls = 0

        def eval(self, _script, _nkeys, key, _ttl):
            self.eval_calls += 1
            self.counts[key] = self.counts.get(key, 0) + 1
            return self.counts[key]

    fake = _CountingRedis()
    monkeypatch.setenv("REDIS_URL", "redis://fake:6379/0")
    monkeypatch.setenv("RATE_LIMIT_PER_MIN", "0")
    monkeypatch.setenv("IP_RATE_LIMIT_PER_MIN", "0")
    config.get_settings.cache_clear()
    monkeypatch.setattr(ratelimit, "_client", lambda: fake)
    monkeypatch.setattr(ratelimit, "_cooldown_until", 0.0)

    try:
        assert ratelimit.allow("tok1") is True
        assert ratelimit.allow_ip("1.2.3.4") is True
        # Strict auth limit (20/min) still enforces even when general rate limits are 0!
        for _ in range(20):
            assert ratelimit.allow_auth_ip("1.2.3.4") is True
        assert ratelimit.allow_auth_ip("1.2.3.4") is False
        assert fake.eval_calls == 21

        # Circuit breaker trips after Redis error and fails open cleanly during cooldown
        class _BrokenRedis:
            def __init__(self):
                self.calls = 0

            def eval(self, *_args):
                self.calls += 1
                raise ConnectionError("redis down")

        broken = _BrokenRedis()
        monkeypatch.setattr(ratelimit, "_client", lambda: broken)
        assert ratelimit.allow_auth_ip("5.6.7.8") is True
        assert ratelimit.allow_auth_ip("5.6.7.8") is True
        assert broken.calls == 1
    finally:
        ratelimit._cooldown_until = 0.0
        config.get_settings.cache_clear()


def test_mailer_implicit_tls_465_headers_and_recipient_injection(monkeypatch):
    sent_messages = []

    class _FakeSMTPSSL:
        def __init__(self, host, port, timeout=None, context=None):
            self.host = host
            self.port = port
            self.context = context

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def ehlo(self):
            pass

        def login(self, user, pw):
            pass

        def send_message(self, msg):
            sent_messages.append((self.port, msg))

    import smtplib
    monkeypatch.setattr(smtplib, "SMTP_SSL", _FakeSMTPSSL)
    monkeypatch.setenv("SMTP_HOST", "email-smtp.us-east-1.amazonaws.com")
    monkeypatch.setenv("SMTP_PORT", "465")
    monkeypatch.setenv("SMTP_USER", "AKIAEXAMPLE")
    monkeypatch.setenv("SMTP_PASSWORD", "secret")
    monkeypatch.setenv("SMTP_FROM", "Mayinsa <info@mayinsa.com>")
    config.get_settings.cache_clear()

    try:
        mailer.send_verification_email("alice@example.com", "https://app.mayinsa.com/verify-email?token=abc")
        assert len(sent_messages) == 1
        port, msg = sent_messages[0]
        assert port == 465
        assert msg["Date"]
        assert msg["Message-ID"] and "@" in msg["Message-ID"]

        with pytest.raises(InvalidInput):
            mailer.send_verification_email("a@example.com, b@example.com", "https://app.mayinsa.com/verify")
    finally:
        config.get_settings.cache_clear()


def test_single_pass_template_does_not_expand_braces(db, monkeypatch):
    monkeypatch.setenv("DOMAIN", "localhost")
    monkeypatch.setenv("API_TOKEN", "tmpl-tok")
    monkeypatch.setenv("JWT_SECRET", "tmpl-jwt")
    config.get_settings.cache_clear()

    from mayinsa.interfaces.dashboard import _page

    try:
        resp = _page("login.html", heading="Hi {{product}}", error="", notice="")
        text = resp.body.decode()
        assert "Hi {{product}}" in text
    finally:
        config.get_settings.cache_clear()


def test_429_html_csp_style_hash_matches_style_body(db, monkeypatch):
    from mayinsa.interfaces import dashboard, http_api

    m = re.search(r"<style>(.*?)</style>", dashboard._RATE_LIMIT_HTML, re.DOTALL)
    assert m is not None
    digest = base64.b64encode(hashlib.sha256(m.group(1).encode("utf-8")).digest()).decode("ascii")
    csp = dashboard._RATE_LIMIT_HEADERS["Content-Security-Policy"]
    assert f"style-src 'self' 'sha256-{digest}'" in csp

    monkeypatch.setenv("DOMAIN", "localhost")
    monkeypatch.setenv("API_TOKEN", "hardening-tok")
    monkeypatch.setenv("JWT_SECRET", "hardening-jwt-secret-key")
    config.get_settings.cache_clear()
    monkeypatch.setattr(dashboard, "allow_ip", lambda ip: False)
    monkeypatch.setattr(http_api, "allow_ip", lambda ip: False)
    try:
        with TestClient(http_api.create_app()) as client:
            r_login = client.get("/login")
            assert r_login.status_code == 429
            assert r_login.text == dashboard._RATE_LIMIT_HTML
            assert r_login.headers["content-security-policy"] == csp
    finally:
        config.get_settings.cache_clear()


def test_spoofed_ip_headers_ignored_by_middlewares(db, monkeypatch):
    from mayinsa.interfaces import dashboard, http_api

    monkeypatch.setenv("DOMAIN", "localhost")
    monkeypatch.setenv("API_TOKEN", "hardening-tok")
    monkeypatch.setenv("JWT_SECRET", "hardening-jwt-secret-key")
    monkeypatch.setenv("OAUTH_ENABLED", "false")
    config.get_settings.cache_clear()

    seen_auth_ips: list[str] = []
    seen_rl_ips: list[str] = []
    monkeypatch.setattr(http_api, "allow_auth_ip", lambda ip: seen_auth_ips.append(ip) or True)
    monkeypatch.setattr(http_api, "allow_ip", lambda ip: seen_rl_ips.append(ip) or True)
    monkeypatch.setattr(dashboard, "allow_ip", lambda ip: seen_rl_ips.append(ip) or True)

    spoof = {"X-Real-IP": "1.2.3.4", "X-Forwarded-For": "5.6.7.8"}
    try:
        with TestClient(http_api.create_app()) as client:
            client.post("/login", headers=spoof, data={"email": "a@b.com", "password": "x"})
            client.get("/v1/projects", headers={**spoof, "Authorization": "Bearer wrong"})
        assert seen_auth_ips and "1.2.3.4" not in seen_auth_ips and "5.6.7.8" not in seen_auth_ips
        assert seen_rl_ips and "1.2.3.4" not in seen_rl_ips and "5.6.7.8" not in seen_rl_ips
    finally:
        config.get_settings.cache_clear()


def test_strict_auth_public_endpoints_hit_allow_auth_ip(db, monkeypatch):
    from mayinsa.interfaces import http_api

    monkeypatch.setenv("DOMAIN", "localhost")
    monkeypatch.setenv("API_TOKEN", "hardening-tok")
    monkeypatch.setenv("JWT_SECRET", "hardening-jwt-secret-key")
    config.get_settings.cache_clear()

    calls: list[str] = []
    monkeypatch.setattr(http_api, "allow_auth_ip", lambda ip: calls.append(ip) or True)

    try:
        with TestClient(http_api.create_app()) as client:
            for path in ("/verify-email", "/register", "/token", "/oauth/consent"):
                before = len(calls)
                client.post(path, data={})
                assert len(calls) == before + 1, f"{path} missed allow_auth_ip"
    finally:
        config.get_settings.cache_clear()


def test_get_signup_redirects_when_oauth_disabled(db, monkeypatch):
    monkeypatch.setenv("DOMAIN", "localhost")
    monkeypatch.setenv("API_TOKEN", "hardening-tok")
    monkeypatch.setenv("JWT_SECRET", "hardening-jwt-secret-key")
    monkeypatch.setenv("OAUTH_ENABLED", "false")
    config.get_settings.cache_clear()

    from mayinsa.interfaces.http_api import create_app

    try:
        with TestClient(create_app()) as client:
            r = client.get("/signup", follow_redirects=False)
            assert r.status_code in (302, 303, 307)
            assert r.headers["location"].endswith("/login?mode=signup")
    finally:
        config.get_settings.cache_clear()


def test_app_api_memories_includes_char_limit(db, monkeypatch):
    monkeypatch.setenv("DOMAIN", "localhost")
    monkeypatch.setenv("API_TOKEN", "hardening-tok")
    monkeypatch.setenv("JWT_SECRET", "hardening-jwt-secret-key")
    config.get_settings.cache_clear()

    email = f"cl-{uuid.uuid4().hex}@example.com"
    pw = "StrongCharLimitPass99!"
    user = accounts.create_user(email, pw, email_verified=True)
    try:
        service.provision_workspace(user["id"])

        proj = f"charproj-{uuid.uuid4().hex[:8]}"
        with identity.acting_as(identity.Caller(user_id=user["id"])):
            service.create_project(proj, title="Char limit test")
            res = service.remember(
                project=proj,
                niche=None,
                type="decision",
                content="Include char_limit in dashboard memory API payloads.",
                subject="dashboard-char-limit",
                origin="user",
            )
            assert res.status.value == "stored"

        from mayinsa.interfaces.http_api import create_app

        with TestClient(create_app()) as client:
            lp = client.get("/login")
            csrf = re.search(r'name="csrf" value="([^"]+)"', lp.text).group(1)
            r_login = client.post(
                "/login",
                data={"email": email, "password": pw, "csrf": csrf, "mode": "login"},
                follow_redirects=False,
            )
            assert r_login.status_code in (302, 303)
            resp = client.get("/app/api/memories", params={"project": proj})
            assert resp.status_code == 200
            items = resp.json()["items"]
            assert items and items[0]["char_limit"] == 400
    finally:
        with system_tx() as cur:
            cur.execute("DELETE FROM fg_users WHERE id = %s", (user["id"],))
        config.get_settings.cache_clear()


def test_ratelimit_client_honors_url_changes_and_transient_errors(monkeypatch):
    import sys
    import types

    calls: list[str] = []
    fail_once = [True]

    def fake_from_url(url, **kwargs):
        calls.append(url)
        if fail_once[0]:
            fail_once[0] = False
            raise RuntimeError("transient redis error")
        return {"url": url}

    fake_redis = types.SimpleNamespace(Redis=types.SimpleNamespace(from_url=fake_from_url))
    monkeypatch.setitem(sys.modules, "redis", fake_redis)
    ratelimit._client.cache_clear()
    try:
        monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:6399/1")
        config.get_settings.cache_clear()
        assert ratelimit._client() is None

        c1 = ratelimit._client()
        assert c1 == {"url": "redis://127.0.0.1:6399/1"}

        monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:6399/2")
        config.get_settings.cache_clear()
        c2 = ratelimit._client()
        assert c2 == {"url": "redis://127.0.0.1:6399/2"}
        assert len(calls) == 3
    finally:
        ratelimit._client.cache_clear()
        config.get_settings.cache_clear()


def test_dcr_register_evicts_unapproved_only_never_approved(db, monkeypatch):
    from mayinsa.interfaces import oauth
    from mayinsa.interfaces.http_api import create_app

    monkeypatch.setenv("DOMAIN", "localhost")
    monkeypatch.setenv("API_TOKEN", "hardening-tok")
    monkeypatch.setenv("JWT_SECRET", "hardening-jwt-secret-key")
    monkeypatch.setattr(oauth, "_MAX_CLIENTS", 2)
    config.get_settings.cache_clear()

    email = f"dcr-{uuid.uuid4().hex}@example.com"
    user = accounts.create_user(email, "StrongDcrPass99!", email_verified=True)
    try:
        service.provision_workspace(user["id"])

        with system_tx() as cur:
            cur.execute("DELETE FROM fg_oauth_state WHERE kind = 'client'")

        with TestClient(create_app()) as client:
            c_app = client.post("/register", json={
                "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
                "client_name": "ApprovedClient",
            }).json()["client_id"]
            oauth_state.approve(user["id"], c_app)

            c_u1 = client.post("/register", json={
                "redirect_uris": ["https://chatgpt.com/connector_platform_oauth_redirect"],
                "client_name": "Unapproved1",
            }).json()["client_id"]
            c_u2 = client.post("/register", json={
                "redirect_uris": ["https://chatgpt.com/connector_platform_oauth_redirect"],
                "client_name": "Unapproved2",
            }).json()["client_id"]

            assert oauth._clients.get(c_app) is not None
            assert oauth._clients.get(c_u1) is None
            assert oauth._clients.get(c_u2) is not None
    finally:
        with system_tx() as cur:
            cur.execute("DELETE FROM fg_users WHERE id = %s", (user["id"],))
            cur.execute("DELETE FROM fg_oauth_state WHERE kind = 'client'")
        config.get_settings.cache_clear()


def test_oauth_code_rejects_stale_sv_and_hardened_inputs(db, monkeypatch):
    from mayinsa.interfaces.http_api import create_app

    monkeypatch.setenv("DOMAIN", "localhost")
    monkeypatch.setenv("API_TOKEN", "hardening-tok")
    monkeypatch.setenv("JWT_SECRET", "hardening-jwt-secret-key")
    config.get_settings.cache_clear()

    assert accounts.authenticate("bad\x00@example.com", "pw") is None
    assert accounts.get_user("not-a-uuid") is None

    email = f"oauth-sv-{uuid.uuid4().hex}@example.com"
    pw1 = "StrongOAuthPass99!"
    user = accounts.create_user(email, pw1, email_verified=True)
    verifier, challenge = _pkce_pair()

    try:
        service.provision_workspace(user["id"])
        with TestClient(create_app()) as client:
            r_nan = client.post(
                "/register",
                content=b'{"redirect_uris":["https://claude.ai/cb"],"x":NaN}',
                headers={"Content-Type": "application/json"},
            )
            assert r_nan.status_code == 400
            r_frag = client.post("/register", json={
                "redirect_uris": ["https://claude.ai/cb#frag"],
            })
            assert r_frag.status_code == 400
            r_nul = client.post("/register", json={
                "redirect_uris": ["https://claude.ai/cb"],
                "client_name": "bad\x00name",
            })
            assert r_nul.status_code == 400
            r_auth_nul = client.get("/authorize", params={
                "client_id": "x\x00y",
                "redirect_uri": "https://claude.ai/cb",
                "response_type": "code",
            })
            assert r_auth_nul.status_code == 400

            r_file = client.post(
                "/token",
                files={"grant_type": ("g.txt", b"authorization_code", "text/plain")},
            )
            assert r_file.status_code == 400

            cid = client.post("/register", json={
                "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
                "client_name": "Claude",
            }).json()["client_id"]
            oauth_state.approve(user["id"], cid)

            auth_params = {
                "client_id": cid,
                "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
                "response_type": "code",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "st1",
            }
            page = client.get("/authorize", params=auth_params)
            rid = re.search(r'name=rid value="([^"]+)"', page.text).group(1)
            r_ol = client.post(
                "/oauth/login",
                data={"rid": rid, "email": email, "password": pw1},
                follow_redirects=False,
            )
            assert r_ol.status_code == 302
            from urllib.parse import parse_qs, urlparse
            code = parse_qs(urlparse(r_ol.headers["location"]).query)["code"][0]

            with system_tx() as cur:
                cur.execute(
                    "UPDATE fg_users SET session_version = session_version + 1 WHERE id = %s",
                    (user["id"],),
                )
            r_tok = client.post("/token", data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
                "client_id": cid,
                "code_verifier": verifier,
            })
            assert r_tok.status_code == 400
    finally:
        with system_tx() as cur:
            cur.execute("DELETE FROM fg_users WHERE id = %s", (user["id"],))
        config.get_settings.cache_clear()


def test_nested_cursor_inside_tx_and_tx_inside_cursor(db):
    from mayinsa import db as pgdb

    uid = str(uuid.uuid4())
    with identity.acting_as(identity.Caller(user_id=uid)):
        with pgdb.tx() as cur:
            with pgdb.cursor() as inner:
                inner.execute("SELECT 1 AS ok")
                assert inner.fetchone() == {"ok": 1}
            cur.execute("CREATE TEMP TABLE _nest_ok (id int) ON COMMIT DROP")
            cur.execute("INSERT INTO _nest_ok VALUES (7)")
            cur.execute("SELECT id FROM _nest_ok")
            assert cur.fetchone() == {"id": 7}

        with pgdb.cursor():
            with pytest.raises(RuntimeError):
                with pgdb.tx():
                    pass
