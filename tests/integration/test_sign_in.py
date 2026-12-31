"""Who gets into an account: only whoever has both its address and its password, for as long
as they are signed in, and never because somebody else guessed, copied or got there first."""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import re
import uuid
from collections.abc import Iterator

import pytest
from starlette.testclient import TestClient

from mayinsa import config
from mayinsa.core import account_end, accounts, agent_keys, mailer, oauth_state, service, workspaces
from mayinsa.core.errors import InvalidInput, NotFound
from mayinsa.db import close_pool, system_cursor, system_tx
from mayinsa.identity import acting_as
from mayinsa.interfaces import sessions
from tests.accounts import own_server
from tests.browser import inside, sign_out

pytestmark = pytest.mark.postgres_only

_PW = "CorrectHorseBattery99!"
_OTHER_PW = "SomebodyElses-Password7"
_BACK = "https://claude.ai/api/mcp/auth_callback"


@pytest.fixture(scope="module")
def app(db):
    from mayinsa import migrate, post_deploy
    from mayinsa.interfaces.http_api import create_app

    with own_server(REQUIRE_EMAIL_VERIFICATION="true", LOGIN_MAX_ATTEMPTS="3") as url:
        migrate.apply_migrations(include_optional=False)
        assert post_deploy.run()["ok"]
        yield create_app(), url


@pytest.fixture()
def server(app, monkeypatch) -> Iterator[TestClient]:
    served, url = app
    monkeypatch.setenv("DATABASE_URL", url)
    close_pool()
    config.get_settings.cache_clear()
    yield TestClient(served)
    with system_tx() as cur:
        cur.execute("DELETE FROM fg_users")
    close_pool()
    config.get_settings.cache_clear()


@pytest.fixture()
def mail(monkeypatch) -> list[tuple[str, str]]:
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(mailer, "send_verification_email", lambda to, url, name=None: sent.append((to, url)))
    monkeypatch.setattr(mailer, "send_password_reset_email", lambda to, url: sent.append((to, url)))
    return sent


def _address() -> str:
    return f"someone-{uuid.uuid4().hex[:12]}@example.com"


def _csrf(page) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)


def _post(client, path: str, page: str | None = None, **fields):
    return client.post(path, data={**fields, "csrf": _csrf(client.get(page or path))},
                       follow_redirects=False)


def _account(**about) -> tuple[str, dict]:
    email = _address()
    user = accounts.create_user(email, _PW, email_verified=True, **about)
    service.provision_workspace(user["id"])
    return email, user


def _sign_in(client, email: str, password: str = _PW):
    return _post(client, "/login", email=email, password=password, mode="login")


def _path(url: str) -> str:
    return "/" + url.split("/", 3)[3]


# ------------------------------------------------------------- somebody else's address
def test_signing_up_with_somebody_elses_address_never_opens_their_account(server, mail):
    email = _address()
    assert _post(server, "/login", "/login?mode=signup", email=email, password=_OTHER_PW,
                 mode="signup").status_code == 200
    [(to, link)] = mail
    assert to == email

    # The owner of the address opens the mail. They don't know that password, so nothing opens.
    owner = TestClient(server.app)
    page = owner.get(_path(link))
    assert "Forgot password?" in page.text and 'name="password" type="password"' in page.text
    token = link.split("token=")[1]
    for guess in ("", _PW):
        refused = _post(owner, "/verify-email", _path(link), token=token, password=guess)
        assert refused.status_code == 401 and "not this account&#x27;s password" in refused.text
        assert not inside(owner)
    assert accounts.get_user_by_email(email)["email_verified"] is False

    # They choose their own, and from then on the first password is worth nothing.
    _post(owner, "/forgot-password", email=email)
    reset = mail[-1][1]
    assert _post(owner, "/reset-password", _path(reset), token=reset.split("token=")[1],
                 password=_PW).headers["location"] == "/login?notice=password_reset"
    assert _sign_in(owner, email).headers["location"] == "/app"
    assert _sign_in(server, email, _OTHER_PW).status_code == 401
    # Nor does the first link still work, with either password.
    assert accounts.confirm_email(token, _OTHER_PW) is None
    assert accounts.confirm_email(token, _PW) is None
    assert server.get(_path(link)).status_code == 400


def test_a_new_password_ends_every_other_way_in(server, mail):
    email, user = _account()
    assert _sign_in(server, email).status_code == 303 and inside(server)
    with acting_as(workspaces.caller(user["id"])):
        key = agent_keys.create_key("scout")["key"]
    assert agent_keys.authenticate(key) is not None
    _post(server, "/forgot-password", email=email)
    reset = mail[-1][1]
    page = server.get(_path(reset))
    assert "make new agent keys" in page.text
    _post(server, "/reset-password", _path(reset), token=reset.split("token=")[1], password=_OTHER_PW)
    assert agent_keys.authenticate(key) is None and not inside(server)


# ----------------------------------------------------------------- guessing and mailing
def test_wrong_guesses_shut_out_strangers_but_not_the_owners_browser(server):
    email, _user = _account()
    assert _sign_in(server, email).status_code == 303
    sign_out(server)
    stranger = TestClient(server.app)
    for _ in range(3):
        page = _sign_in(stranger, email, "a wrong guess")
        assert page.status_code == 401 and "pauses for 15 minutes" in page.text
    assert _sign_in(stranger, email).status_code == 401  # even the right one, for now
    # A browser known to somebody else's account is a stranger to this one.
    other, _ = _account()
    assert _sign_in(stranger, other).status_code == 303
    stranger.cookies.delete("mayinsa_session")
    assert _sign_in(stranger, email).status_code == 401
    assert _sign_in(server, email).status_code == 303


def test_asking_again_and_again_does_not_fill_an_inbox(server, mail):
    email, _user = _account()
    for _ in range(9):
        assert "If an account exists" in _post(server, "/forgot-password", email=email).text
    assert len(mail) == 5
    # Every one that was sent still works.
    assert all(server.get(_path(url)).status_code == 200 for _to, url in mail)


def test_the_answer_does_not_wait_for_the_mail(server, monkeypatch):
    """How long it takes must not tell whether the address has an account."""
    from mayinsa.interfaces import account_pages

    order: list[str] = []
    step = account_pages._step
    monkeypatch.setattr(account_pages, "_step",
                        lambda *a, **k: (order.append("answered"), step(*a, **k))[1])
    monkeypatch.setattr(mailer, "send_password_reset_email", lambda to, url: order.append("mailed"))
    email, _user = _account()
    page = server.get("/forgot-password")
    order.clear()
    server.post("/forgot-password", data={"email": email, "csrf": _csrf(page)})
    assert order == ["answered", "mailed"]


# -------------------------------------------------------------------------- signing out
def test_a_copied_session_ends_when_the_person_signs_out(server):
    email, _user = _account()
    _sign_in(server, email)
    copy = server.cookies.get("mayinsa_session")
    elsewhere = TestClient(server.app)
    _sign_in(elsewhere, email)
    thief = TestClient(server.app)
    thief.cookies.set("mayinsa_session", copy)
    assert inside(thief)
    sign_out(server)
    assert not inside(server) and not inside(thief)
    assert inside(elsewhere)  # their other browser stays signed in


def test_signing_in_through_the_tls_proxy(server, monkeypatch):
    """The browser is on https://<DOMAIN> while the server behind nginx is reached at another
    address over plain http. Only the public address may send a form."""
    email, _user = _account()
    monkeypatch.setenv("DOMAIN", "Memory.Example.COM/")  # typed by hand: it still counts
    monkeypatch.setenv("OPEN_SIGNUP", "false")
    config.get_settings.cache_clear()
    behind = TestClient(server.app, base_url="http://memory.example.com")
    page = behind.get("/login")
    assert 'class="switch"' not in page.text  # nobody new may sign up here
    cookie = page.headers["set-cookie"].split(";", 1)[0]

    def signing_in_from(origin: str):
        return behind.post("/login", headers={"Origin": origin, "Cookie": cookie}, data={
            "email": email, "password": _PW, "csrf": _csrf(page)}, follow_redirects=False)

    for foreign in ("https://evil.example", "http://memory.example.com"):
        refused = signing_in_from(foreign)
        assert refused.status_code == 403, foreign
        assert refused.json()["detail"] == "This request must come from this site's own pages."
    assert signing_in_from("https://memory.example.com").headers["location"] == "/app"


def test_the_website_learns_only_that_someone_is_signed_in(server, monkeypatch):
    """The front page lives on the address above the app's. It may offer the way back in, and
    what tells it so names nobody and opens nothing."""
    email, _user = _account()

    def notes(answer) -> list[str]:
        return [c for c in answer.headers.get_list("set-cookie")
                if c.startswith(f"{sessions.HERE_COOKIE}=")]

    assert notes(_sign_in(server, email)) == []  # no website, or one somewhere else: nothing said
    monkeypatch.setenv("DOMAIN", "app.example.com")
    for site, told in (("other.example", False), ("ample.com", False), ("example.com", True)):
        monkeypatch.setenv("STATIC_SITE_DOMAIN", site)
        config.get_settings.cache_clear()
        assert bool(notes(server.get("/app"))) is told, site  # signed in before it could be told
    [note] = notes(server.get("/app"))
    assert note.startswith(f"{sessions.HERE_COOKIE}=1;") and "Domain=example.com" in note
    assert "Secure" in note and "HttpOnly" not in note

    behind = TestClient(server.app, base_url="https://app.example.com")
    behind.cookies.set(sessions.HERE_COOKIE, "1")
    assert not inside(behind)  # the note alone is no way in
    [gone] = notes(behind.get("/login"))  # and it goes as soon as it is wrong
    assert "Max-Age=0" in gone and "Domain=example.com" in gone


def test_the_page_after_signing_in_is_private(server):
    email, _user = _account()
    assert server.get("/", follow_redirects=False).headers["location"] == "/login"
    forged = {"email": email, "password": _PW, "csrf": "forged"}
    assert server.post("/login", data=forged).status_code == 403
    _sign_in(server, email)
    page = server.get("/app")
    assert email in page.text and page.headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert next(c for c in server.cookies.jar if c.name == sessions.SESSION_COOKIE
                ).has_nonstandard_attr("HttpOnly")
    assert server.get("/v1/projects").status_code == 401  # it opens nothing for programs
    # Signing out takes this site's own page too.
    server.post("/sign-out", data={"csrf": "forged"})
    assert inside(server)
    assert server.post("/sign-out", data={"csrf": _csrf(page)}, headers={
        "Origin": "https://attacker.example"}).status_code == 403
    assert inside(server)
    assert sign_out(server).headers["location"] == "/login" and not inside(server)


# --------------------------------------------------------------------- connecting an app
def _connecting(client, redirect: str = _BACK, name: str = "Claude"):
    cid = client.post("/register", json={"client_name": name, "redirect_uris": [redirect]}).json()["client_id"]
    verifier = uuid.uuid4().hex * 2
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    page = client.get("/authorize", params={"client_id": cid, "redirect_uri": redirect,
                                            "code_challenge": challenge, "code_challenge_method": "S256"})
    rid = re.search(r'name=rid value="([^"]+)"', page.text).group(1)
    return cid, verifier, rid, page


def _connect(client, email: str) -> tuple[str, str, str, dict]:
    cid, verifier, rid, _page = _connecting(client)
    done = client.post("/oauth/login", data={"rid": rid, "email": email, "password": _PW},
                       follow_redirects=False)
    code = re.search(r"code=([^&]+)", done.headers["location"]).group(1)
    return cid, verifier, code, _exchange(client, cid, verifier, code).json()


def _exchange(client, cid: str, verifier: str, code: str):
    return client.post("/token", data={"grant_type": "authorization_code", "code": code,
                                       "code_verifier": verifier, "redirect_uri": _BACK, "client_id": cid})


def _renew(client, cid: str, token: str):
    return client.post("/token", data={"grant_type": "refresh_token", "refresh_token": token,
                                       "client_id": cid})


def test_two_browsers_signed_in_at_the_same_moment_are_two_sessions(monkeypatch):
    now = sessions.time.time()
    monkeypatch.setattr(sessions.time, "time", lambda: now)
    assert sessions.mint_session("somebody") != sessions.mint_session("somebody")


def test_the_sign_in_page_names_where_the_access_goes(server):
    """An app's name is only what it calls itself."""
    _cid, _v, rid, page = _connecting(server, "https://not-claude.example/cb", name="Claude")
    assert "<b>not-claude.example</b>" in page.text
    for path in (f"/signup?rid={rid}", f"/signup?rid={rid}&login=1"):
        assert "<b>not-claude.example</b>" in server.get(path).text
    wrong = server.post("/oauth/login", data={"rid": rid, "email": _address(), "password": "nope"})
    assert wrong.status_code == 401 and "<b>not-claude.example</b>" in wrong.text
    _cid, _v, _rid, local = _connecting(server, "http://127.0.0.1:4321/cb")
    assert "an app on this computer" in local.text


def test_a_link_to_somebody_elses_connection_can_not_be_finished(server):
    email, _user = _account()
    attacker = TestClient(server.app)
    _cid, _v, rid, _page = _connecting(attacker)
    assert server.get(f"/signup?rid={rid}").status_code == 400
    _sign_in(server, email)
    for path, fields in (("/oauth/login", {"email": email, "password": _PW}),
                         ("/oauth/signup", {"email": _address(), "password": _PW}), ("/oauth/consent", {})):
        refused = server.post(path, data={"rid": rid, **fields}, follow_redirects=False)
        assert refused.status_code == 400 and "location" not in refused.headers, path


def _age_used_tokens(by: str = "25 hours") -> None:
    with system_tx() as cur:
        cur.execute("UPDATE fg_oauth_state SET created_at = created_at - %s::interval "
                    "WHERE kind = 'used'", (by,))


@pytest.mark.parametrize("stolen", ["code", "refresh"])
def test_a_spent_secret_that_comes_back_ends_the_connection(server, stolen):
    from mayinsa.interfaces import oauth

    email, user = _account()
    cid, verifier, code, first = _connect(server, email)
    newer = _renew(server, cid, first["refresh_token"]).json()

    def again():
        return (_exchange(server, cid, verifier, code) if stolen == "code"
                else _renew(server, cid, first["refresh_token"]))

    # Right away it is an app repeating a request whose answer got lost. No harm done.
    assert again().status_code == (400 if stolen == "code" else 200)
    assert oauth.bearer_caller(newer["access_token"]) is not None
    # Later it means two parties hold it.
    _age_used_tokens()
    assert again().status_code == 400
    assert oauth.bearer_caller(newer["access_token"]) is None
    assert _renew(server, cid, newer["refresh_token"]).status_code == 400
    assert oauth_state.approved(user["id"], cid) is None


def test_two_windows_of_one_app_both_stay_connected(server):
    """Both started with the same renewal token, and each renews when it needs to."""
    from mayinsa.interfaces import oauth

    email, _user = _account()
    cid, _v, _code, first = _connect(server, email)
    one = _renew(server, cid, first["refresh_token"]).json()
    _age_used_tokens("8 hours")
    other = _renew(server, cid, first["refresh_token"])
    assert other.status_code == 200 and other.json()["refresh_token"] != one["refresh_token"]
    for window in (one, other.json()):
        assert oauth.bearer_caller(window["access_token"]) is not None
        assert _renew(server, cid, window["refresh_token"]).status_code == 200


def test_an_app_holds_its_tokens_and_a_key_holds_itself(server):
    """Nothing is locked for an app here. An extension that locks reads what came along."""
    from mayinsa.interfaces import oauth

    email, user = _account()
    cid, _v, _code, first = _connect(server, email)
    for tokens in (first, _renew(server, cid, first["refresh_token"]).json()):
        assert oauth.bearer_caller(tokens["access_token"]).held is None
        assert "." not in tokens["refresh_token"]
    with acting_as(workspaces.caller(user["id"])):
        key = agent_keys.create_key("scout")["key"]
    caller = oauth.bearer_caller(key)
    assert caller.held == key and key not in repr(caller) + str(caller)
    assert caller == dataclasses.replace(caller, held=None)
    shared = oauth.bearer_caller(config.get_settings().api_token)
    assert shared is None or shared.held is None


def test_a_renewal_token_gives_no_endless_supply(server, monkeypatch):
    monkeypatch.setattr(oauth_state, "_MOST_REPEATS", 2)
    email, _user = _account()
    cid, _v, _code, first = _connect(server, email)
    for _when in ("before its first use", "after it"):
        assert _renew(server, "another-app", first["refresh_token"]).status_code == 400
        assert _renew(server, cid, first["refresh_token"]).status_code == 200
    said = [_renew(server, cid, first["refresh_token"]).status_code for _ in range(3)]
    assert said == [200, 400, 400]


def test_an_app_that_is_disconnected_gets_no_second_token(server):
    email, user = _account()
    cid, _v, _code, first = _connect(server, email)
    _renew(server, cid, first["refresh_token"])
    oauth_state.revoke_connection(user["id"], cid)
    assert _renew(server, cid, first["refresh_token"]).status_code == 400


def test_an_app_left_alone_for_months_is_still_connected(server):
    email, _user = _account()
    cid, _v, _code, first = _connect(server, email)
    with system_tx() as cur:
        cur.execute("UPDATE fg_oauth_state SET expires_at = expires_at - interval '170 days' "
                    "WHERE kind = 'refresh' AND data->>'client_id' = %s", (cid,))
    assert _renew(server, cid, first["refresh_token"]).status_code == 200


def test_an_old_secret_can_not_end_a_connection_made_afterwards(server):
    from mayinsa.interfaces import oauth

    email, user = _account()
    cid, _v, _code, first = _connect(server, email)
    _renew(server, cid, first["refresh_token"])
    _age_used_tokens()
    oauth_state.revoke_connection(user["id"], cid)
    oauth_state.approve(user["id"], cid)
    renewal = oauth._mint_refresh(cid, user["id"], "mcp")
    assert _renew(server, cid, first["refresh_token"]).status_code == 400
    assert _renew(server, cid, renewal).status_code == 200


# ----------------------------------------------------------------- the server's own account
def test_the_servers_token_never_moves_on_to_another_administrator(server, monkeypatch):
    from mayinsa.interfaces import oauth
    from tests.accounts import TOKEN

    first_email, first = _account(is_admin=True)
    _second_email, second = _account(is_admin=True)
    assert accounts.operator_id() == first["id"]
    with pytest.raises(InvalidInput, match="OPERATOR_USER_ID"):
        account_end.delete_account(first["id"], _PW)
    accounts.set_active(first_email, False)
    with pytest.raises(NotFound, match="OPERATOR_USER_ID"):
        accounts.operator_id()
    assert oauth.bearer_caller(TOKEN) is None

    monkeypatch.setenv("OPERATOR_USER_ID", second["id"])
    config.get_settings.cache_clear()
    assert oauth.bearer_caller(TOKEN).user_id == second["id"]
    monkeypatch.setenv("OPERATOR_USER_ID", first["id"])  # named, but switched off
    config.get_settings.cache_clear()
    assert oauth.bearer_caller(TOKEN) is None


def test_deleting_an_account_leaves_nothing_it_said_in_the_log(server):
    email, user = _account()
    who = workspaces.caller(user["id"], actor=f"user:{user['id']}")
    with acting_as(who):
        service.create_project("private")
        key = agent_keys.create_key("scout", actor=email)
        kept = service.remember(project="private", type="idea", niche=None, content="Keep me.")
        gone = service.remember(project="private", type="idea", niche=None, content="Secret plan.")
        service.forget(kept.id, project="private", reason="a private reason")
    with acting_as(agent_keys.authenticate(key["key"])):
        service.forget(gone.id, project="private", reason="an agent's private reason", force=True)
    ours = ("SELECT count(*) AS n, count(*) FILTER (WHERE detail::text LIKE '%%private%%' OR "
            "detail::text LIKE '%%scout%%' OR actor LIKE '%%' || %s || '%%' OR actor = %s) AS said "
            "FROM fg_audit_log WHERE memory_id::text = ANY(%s)")
    args = (user["id"], email, [kept.id, gone.id, key["id"]])
    with system_cursor() as cur:
        cur.execute(ours, args)
        before = cur.fetchone()
    assert before["n"] >= 3 and before["said"] >= 3
    account_end.delete_account(user["id"], _PW)
    with system_cursor() as cur:
        cur.execute(ours, args)
        after = cur.fetchone()
    assert after == {"n": before["n"], "said": 0}
