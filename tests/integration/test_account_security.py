"""Phase 3: public self-serve email verification, password reset, login lockout,
Free-Beta quotas, account export, GDPR deletion, mailer hygiene, and auth throttling."""

from __future__ import annotations

import base64
import hashlib
import re
import uuid

import pytest
from starlette.testclient import TestClient

from mayinsa import config, identity, ratelimit
from mayinsa.core import accounts, agent_keys, mailer, service
from mayinsa.core.errors import InvalidInput
from mayinsa.db import system_cursor, system_tx

pytestmark = pytest.mark.postgres_only


def _token_from_url(url: str) -> str:
    return url.split("token=", 1)[1].split("&", 1)[0]


def _csrf_of(html_text: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', html_text).group(1)


def _pkce_pair() -> tuple[str, str]:
    verifier = "verifier-" + uuid.uuid4().hex + "-padding-to-meet-length"
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def test_email_verification_and_resend_lifecycle(db, monkeypatch):
    monkeypatch.setenv("DOMAIN", "localhost")
    monkeypatch.setenv("API_TOKEN", "phase3-verify-token")
    monkeypatch.setenv("JWT_SECRET", "phase3-verify-jwt-secret")
    monkeypatch.setenv("REQUIRE_EMAIL_VERIFICATION", "true")
    config.get_settings.cache_clear()

    sent: list[tuple[str, str, str | None]] = []
    monkeypatch.setattr(mailer, "send_verification_email",
                        lambda to, url, name=None: sent.append((to, url, name)))

    email = f"verify-{uuid.uuid4().hex}@example.com"
    pw = "CorrectHorseBattery99!"
    from mayinsa.interfaces.http_api import create_app

    try:
        with TestClient(create_app()) as client:
            signup_page = client.get("/login?mode=signup")
            r_signup = client.post("/login", data={
                "email": email, "password": pw, "csrf": _csrf_of(signup_page.text), "mode": "signup",
            }, follow_redirects=False)
            assert r_signup.status_code == 200
            assert "Check your email" in r_signup.text
            assert not any("session" in c.name for c in client.cookies.jar)
            assert len(sent) == 1 and sent[0][0] == email
            tok1 = _token_from_url(sent[0][1])

            # Wrong password gives generic 401 (no email-verification enumeration hint).
            lp = client.get("/login")
            r_bad = client.post("/login", data={
                "email": email, "password": "WrongPassword123!", "csrf": _csrf_of(lp.text), "mode": "login",
            }, follow_redirects=False)
            assert r_bad.status_code == 401
            assert "Incorrect email or password" in r_bad.text
            assert "verify" not in r_bad.text.lower()

            # Correct password before verification returns 403 asking to verify email.
            lp2 = client.get("/login")
            r_unver = client.post("/login", data={
                "email": email, "password": pw, "csrf": _csrf_of(lp2.text), "mode": "login",
            }, follow_redirects=False)
            assert r_unver.status_code == 403
            assert "verify your email" in r_unver.text.lower()
            assert client.get("/app/api/bootstrap").status_code == 401

            # Email scanner GET prefetch does NOT burn the verification token.
            g1 = client.get(f"/verify-email?token={tok1}")
            g2 = client.get(f"/verify-email?token={tok1}")
            assert g1.status_code == 200 and g2.status_code == 200
            assert "Verify &amp; open workspace" in g2.text

            # Neutral resend response matches for unknown vs unverified email, only sending to unverified.
            rs_unknown_p = client.get("/resend-verification")
            rs_unknown = client.post("/resend-verification", data={
                "email": f"nobody-{uuid.uuid4().hex}@example.com", "csrf": _csrf_of(rs_unknown_p.text),
            })
            rs_real_p = client.get("/resend-verification")
            rs_real = client.post("/resend-verification", data={
                "email": email, "csrf": _csrf_of(rs_real_p.text),
            })
            assert rs_unknown.status_code == 200 and rs_real.status_code == 200
            assert "If an unverified account exists" in rs_unknown.text
            assert "If an unverified account exists" in rs_real.text
            assert len(sent) == 2
            tok2 = _token_from_url(sent[1][1])
            assert tok2 != tok1

            # Both the prior and resent verification tokens stay valid until one is consumed
            # (so clicking a slightly delayed email link still works).
            assert client.get(f"/verify-email?token={tok1}").status_code == 200

            # POST /verify-email verifies the account, issues session cookie, and redirects to /app.
            v_form = client.get(f"/verify-email?token={tok2}")
            assert v_form.status_code == 200
            v_post = client.post("/verify-email", data={
                "token": tok2, "csrf": _csrf_of(v_form.text),
            }, follow_redirects=False)
            assert v_post.status_code == 303 and v_post.headers["location"] == "/app"
            boot = client.get("/app/api/bootstrap")
            assert boot.status_code == 200 and boot.json()["user"]["email"] == email

            # Consuming tok2 invalidated all verification tokens including tok1 and tok2.
            assert client.get(f"/verify-email?token={tok1}").status_code == 400
            assert client.get(f"/verify-email?token={tok2}").status_code == 400
            client.cookies.clear()
            lp_r = client.get("/login")
            r_replay = client.post("/verify-email", data={
                "token": tok2, "csrf": _csrf_of(lp_r.text),
            }, follow_redirects=False)
            assert r_replay.status_code == 400
            assert not any("session" in c.name for c in client.cookies.jar)
    finally:
        with system_tx() as cur:
            cur.execute("DELETE FROM fg_users WHERE email = %s", (email,))
        config.get_settings.cache_clear()


def test_oauth_signup_requires_verification_before_issuing_code(db, monkeypatch):
    monkeypatch.setenv("DOMAIN", "localhost")
    monkeypatch.setenv("API_TOKEN", "phase3-oauth-verify-token")
    monkeypatch.setenv("JWT_SECRET", "phase3-oauth-verify-jwt")
    monkeypatch.setenv("REQUIRE_EMAIL_VERIFICATION", "true")
    config.get_settings.cache_clear()

    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(mailer, "send_verification_email",
                        lambda to, url, name=None: sent.append((to, url)))

    email = f"oauth-verify-{uuid.uuid4().hex}@example.com"
    pw = "CorrectHorseBattery99!"
    from mayinsa.interfaces.http_api import create_app

    try:
        with TestClient(create_app()) as client:
            cid = client.post("/register", json={
                "client_name": "Verify Test Client",
                "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
            }).json()["client_id"]
            _, challenge = _pkce_pair()

            def _rid() -> str:
                auth = client.get("/authorize", params={
                    "client_id": cid,
                    "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "state": "s1",
                })
                assert auth.status_code == 200
                return re.search(r'name=rid value="([^"]+)"', auth.text).group(1)

            rid1 = _rid()
            r_signup = client.post("/oauth/signup", data={
                "rid": rid1, "email": email, "password": pw, "name": "OAuth User",
            }, follow_redirects=False)
            assert r_signup.status_code == 200
            assert "Verify your email" in r_signup.text
            assert "code=" not in (r_signup.headers.get("location") or "")
            assert len(sent) == 1

            # Signing in over OAuth before verifying returns 403 and no auth code.
            rid2 = _rid()
            r_unver = client.post("/oauth/login", data={
                "rid": rid2, "email": email, "password": pw,
            }, follow_redirects=False)
            assert r_unver.status_code == 403
            assert "verify your email" in r_unver.text.lower()

            # Complete verification, then OAuth login succeeds with 302 + auth code.
            tok = _token_from_url(sent[0][1])
            vf = client.get(f"/verify-email?token={tok}")
            assert client.post("/verify-email", data={"token": tok, "csrf": _csrf_of(vf.text)},
                               follow_redirects=False).status_code == 303

            r_ok = client.post("/oauth/login", data={
                "rid": rid2, "email": email, "password": pw,
            }, follow_redirects=False)
            assert r_ok.status_code == 302
            assert "code=" in r_ok.headers["location"]
    finally:
        with system_tx() as cur:
            cur.execute("DELETE FROM fg_users WHERE email = %s", (email,))
        config.get_settings.cache_clear()


def test_login_lockout_and_password_reset_revokes_refresh(db, monkeypatch):
    monkeypatch.setenv("DOMAIN", "localhost")
    monkeypatch.setenv("API_TOKEN", "phase3-lockout-token")
    monkeypatch.setenv("JWT_SECRET", "phase3-lockout-jwt")
    monkeypatch.setenv("LOGIN_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("LOGIN_LOCKOUT_SECONDS", "600")
    config.get_settings.cache_clear()

    resets: list[tuple[str, str]] = []
    monkeypatch.setattr(mailer, "send_password_reset_email",
                        lambda to, url: resets.append((to, url)))

    email = f"lockout-{uuid.uuid4().hex}@example.com"
    old_pw = "InitialHorseBattery1!"
    new_pw = "ResetHorseBattery2!"
    user = accounts.create_user(email, old_pw, name="Lockout User", email_verified=True)
    service.provision_workspace(user["id"])

    from mayinsa.interfaces.http_api import create_app

    try:
        with TestClient(create_app()) as client:
            # 3 failed logins lock the account.
            for _ in range(3):
                assert accounts.authenticate(email, "wrong-password-1") is None
            # 4th attempt even with the exact right password is rejected while locked.
            assert accounts.authenticate(email, old_pw) is None

            # Issue an OAuth refresh token for this user so we can prove reset revokes it.
            cid = client.post("/register", json={
                "client_name": "Reset Client",
                "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
            }).json()["client_id"]
            verifier, challenge = _pkce_pair()
            from mayinsa.core import oauth_state
            oauth_state.approve(user["id"], cid)
            auth = client.get("/authorize", params={
                "client_id": cid,
                "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            })
            # Simulate direct session auth on /authorize? Actually issue refresh directly via oauth_state.
            from mayinsa.interfaces.oauth import _mint_refresh
            rt = _mint_refresh(cid, user["id"], "mcp")
            assert auth.status_code == 200

            # Forgot password gives identical neutral page for unknown vs known email.
            fp1 = client.get("/forgot-password")
            r_unk = client.post("/forgot-password", data={
                "email": f"missing-{uuid.uuid4().hex}@example.com", "csrf": _csrf_of(fp1.text),
            })
            fp2 = client.get("/forgot-password")
            r_known = client.post("/forgot-password", data={
                "email": email, "csrf": _csrf_of(fp2.text),
            })
            assert r_unk.status_code == 200 and r_known.status_code == 200
            assert "If an account exists" in r_unk.text and "If an account exists" in r_known.text
            assert len(resets) == 1
            rtok = _token_from_url(resets[0][1])

            # GET /reset-password peeks without burning.
            rp1 = client.get(f"/reset-password?token={rtok}")
            rp2 = client.get(f"/reset-password?token={rtok}")
            assert rp1.status_code == 200 and rp2.status_code == 200

            # Weak password fails validation (400) WITHOUT consuming reset token.
            r_weak = client.post("/reset-password", data={
                "token": rtok, "password": "short", "csrf": _csrf_of(rp2.text),
            })
            assert r_weak.status_code == 400
            assert "at least 8 characters" in r_weak.text

            # Valid reset succeeds, redirects to /login?notice=password_reset, clears lockout,
            # and revokes OAuth refresh tokens.
            r_ok = client.post("/reset-password", data={
                "token": rtok, "password": new_pw, "csrf": _csrf_of(r_weak.text),
            }, follow_redirects=False)
            assert r_ok.status_code == 303
            assert r_ok.headers["location"] == "/login?notice=password_reset"

            # Replaying reset token fails on both GET and direct POST without changing password.
            assert client.get(f"/reset-password?token={rtok}").status_code == 400
            lp_r = client.get("/login")
            r_replay = client.post("/reset-password", data={
                "token": rtok, "password": "HijackedPassword99!", "csrf": _csrf_of(lp_r.text),
            }, follow_redirects=False)
            assert r_replay.status_code == 400
            assert accounts.authenticate(email, "HijackedPassword99!") is None
            # OAuth refresh token minted before reset was revoked.
            assert client.post("/token", data={
                "grant_type": "refresh_token", "refresh_token": rt, "client_id": cid,
            }).status_code == 400
            # Account is unlocked, old password fails, new password succeeds.
            assert accounts.authenticate(email, old_pw) is None
            assert accounts.authenticate(email, new_pw)["id"] == user["id"]
    finally:
        with system_tx() as cur:
            cur.execute("DELETE FROM fg_users WHERE email = %s", (email,))
        config.get_settings.cache_clear()


def test_quotas_export_and_gdpr_account_deletion(db, monkeypatch):
    monkeypatch.setenv("DOMAIN", "localhost")
    monkeypatch.setenv("API_TOKEN", "phase3-quota-token")
    monkeypatch.setenv("JWT_SECRET", "phase3-quota-jwt")
    monkeypatch.setenv("QUOTA_MAX_PROJECTS", "2")
    monkeypatch.setenv("QUOTA_MAX_MEMORIES", "3")
    monkeypatch.setenv("QUOTA_MAX_AGENT_KEYS", "2")
    config.get_settings.cache_clear()

    email_a = f"quota-a-{uuid.uuid4().hex}@example.com"
    email_b = f"quota-b-{uuid.uuid4().hex}@example.com"
    pw = "QuotaHorseBattery99!"
    ua = accounts.create_user(email_a, pw, name="Tenant A", email_verified=True)
    ub = accounts.create_user(email_b, pw, name="Tenant B", email_verified=True)
    service.provision_workspace(ua["id"])
    service.provision_workspace(ub["id"])

    from mayinsa.interfaces.http_api import create_app

    try:
        # 1) Per-tenant quotas enforced for A without blocking B.
        with identity.acting_as(identity.Caller(actor=email_a, user_id=ua["id"])):
            service.create_project("p1")
            service.create_project("p2")
            with pytest.raises(InvalidInput, match="project limit reached"):
                service.create_project("p3")

            r1 = service.remember(project="p1", niche=None, type="decision",
                                  content="Use explicit leases on shared tasks.",
                                  metadata={"topic": "leases"})
            service.remember(project="p1", niche=None, type="idea", content="Second memory for A.")
            service.remember(project="p2", niche=None, type="idea", content="Third memory for A.")
            with pytest.raises(InvalidInput, match="memory limit reached"):
                service.remember(project="p2", niche=None, type="idea", content="Fourth memory denied.")

            # Updating/superseding an existing item still works when at live memory cap!
            upd = service.update(r1.id, project="p1", content="Use short leases with heartbeats.")
            assert upd.status.value == "updated"

            agent_keys.create_key("bot-1", default_project="p1")
            agent_keys.create_key("bot-2", default_project="p2")
            with pytest.raises(InvalidInput, match="at most 2 active agent keys"):
                agent_keys.create_key("bot-3", default_project="p1")

            # Add board state and handoff note so deletion exercises every tenant table.
            with identity.acting_as(identity.Caller(actor="agent:bot-1", user_id=ua["id"], agent="bot-1")):
                service.board_claim("p1", "#1", note="claiming for delete cascade check")
                service.handoff_send("p1", "Note that must cascade away on account delete.")

        with identity.acting_as(identity.Caller(actor=email_b, user_id=ub["id"])):
            service.create_project("b-proj")
            service.remember(project="b-proj", niche=None, type="idea", content="Tenant B durable secret memory.")

        with TestClient(create_app()) as client:
            lp = client.get("/login")
            r_login = client.post("/login", data={
                "email": email_a, "password": pw, "csrf": _csrf_of(lp.text), "mode": "login",
            }, follow_redirects=False)
            assert r_login.status_code == 303
            boot = client.get("/app/api/bootstrap").json()
            csrf = boot["csrf"]
            assert boot["usage"] == {
                "projects": 2, "projects_limit": 2,
                "memories": 3, "memories_limit": 3,
                "agent_keys": 2, "agent_keys_limit": 2,
            }

            # 2) Export contains A's data and NEVER B's data.
            exp = client.get("/app/api/account/export")
            assert exp.status_code == 200
            assert "application/x-ndjson" in exp.headers["content-type"]
            assert "Third memory for A." in exp.text
            assert "Tenant B durable secret memory." not in exp.text

            # 3) Account deletion validates confirmation & password, then hard-deletes A's data.
            assert client.post("/app/api/account/delete", headers={"X-CSRF-Token": csrf},
                               json={"password": pw, "confirm": "nope"}).status_code == 400
            assert client.post("/app/api/account/delete", headers={"X-CSRF-Token": csrf},
                               json={"password": "WrongPassword9!", "confirm": "DELETE"}).status_code == 400

            r_del = client.post("/app/api/account/delete", headers={"X-CSRF-Token": csrf},
                                json={"password": pw, "confirm": "DELETE"})
            assert r_del.status_code == 200 and r_del.json()["deleted"] is True
            assert client.get("/app/api/bootstrap").status_code == 401

        with system_cursor() as cur:
            cur.execute("SELECT 1 FROM fg_users WHERE id = %s", (ua["id"],))
            assert cur.fetchone() is None
            cur.execute("SELECT 1 FROM fg_projects WHERE owner_user_id = %s", (ua["id"],))
            assert cur.fetchone() is None
            cur.execute("SELECT 1 FROM fg_agent_keys WHERE owner_user_id = %s", (ua["id"],))
            assert cur.fetchone() is None
            cur.execute("SELECT actor FROM fg_audit_log WHERE memory_id = %s AND action = 'delete_account'",
                        (ua["id"],))
            audit = cur.fetchone()
            assert audit is not None and audit["actor"] == f"deleted-user:{ua['id'][:8]}"
            # Tenant B remains intact.
            cur.execute("SELECT 1 FROM fg_projects WHERE owner_user_id = %s", (ub["id"],))
            assert cur.fetchone() is not None

        # Sole active admin protection.
        admin_email = f"sole-admin-{uuid.uuid4().hex}@example.com"
        admin = accounts.create_user(admin_email, pw, is_admin=True, email_verified=True)
        try:
            with system_cursor() as cur:
                cur.execute("SELECT count(*) AS n FROM fg_users WHERE is_admin = true AND is_active = true")
                admin_cnt = int(cur.fetchone()["n"])
            if admin_cnt == 1:
                with pytest.raises(InvalidInput, match="sole active administrator"):
                    accounts.delete_account(admin["id"], pw)
        finally:
            with system_tx() as cur:
                cur.execute("DELETE FROM fg_users WHERE id = %s", (admin["id"],))
    finally:
        with system_tx() as cur:
            cur.execute("DELETE FROM fg_users WHERE email IN (%s, %s)", (email_a, email_b))
        config.get_settings.cache_clear()


def test_mailer_and_auth_rate_limiter_unit(monkeypatch):
    import smtplib

    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_PORT", "587")
    monkeypatch.setenv("SMTP_USER", "apikey")
    monkeypatch.setenv("SMTP_PASSWORD", "s3cret")
    monkeypatch.setenv("SMTP_FROM", "Mayinsa <noreply@mayinsa.com>")
    config.get_settings.cache_clear()

    with pytest.raises(InvalidInput, match="recipient email"):
        mailer.send_email("bad\r\n@example.com", "Hello", "Body")
    with pytest.raises(InvalidInput, match="email subject"):
        mailer.send_email("user@example.com", "Bad\nSubject", "Body")

    events: list[tuple[str, object]] = []

    class _FakeSMTP:
        def __init__(self, host, port, timeout=None, context=None):
            events.append(("init", (host, port, timeout)))
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def ehlo(self):
            events.append(("ehlo", None))
        def starttls(self, context=None):
            events.append(("starttls", True))
        def login(self, u, p):
            events.append(("login", (u, p)))
        def send_message(self, msg):
            events.append(("send", msg["To"]))

    monkeypatch.setattr(smtplib, "SMTP", _FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", _FakeSMTP)
    mailer.send_email("user@example.com", "Verify", "Hello")
    assert [e[0] for e in events] == ["init", "ehlo", "starttls", "ehlo", "login", "send"]

    events.clear()
    monkeypatch.setenv("SMTP_PORT", "465")
    config.get_settings.cache_clear()
    mailer.send_email("user@example.com", "Reset", "Hi", html_body="<p>Hi</p>")
    assert [e[0] for e in events] == ["init", "login", "send"]

    # Rate limiter allow_auth_ip caps at min(20, IP_RATE_LIMIT_PER_MIN).
    counts: dict[str, int] = {}

    class _FakeRedis:
        def incr(self, k):
            counts[k] = counts.get(k, 0) + 1
            return counts[k]
        def expire(self, k, ttl):
            return True

    monkeypatch.setenv("IP_RATE_LIMIT_PER_MIN", "60")
    config.get_settings.cache_clear()
    monkeypatch.setattr(ratelimit, "_client", lambda: _FakeRedis())
    assert all(ratelimit.allow_auth_ip("203.0.113.5") for _ in range(20))
    assert ratelimit.allow_auth_ip("203.0.113.5") is False
    config.get_settings.cache_clear()
