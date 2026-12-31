"""Everybody who uses ChatGPT or Claude on the web comes from the same few addresses. One person's
app must never use up what the others may ask, and guessing from such an address must stay slow."""

from __future__ import annotations

import time
import uuid
from collections import Counter

import pytest

from mayinsa import config, ratelimit
from mayinsa.core import accounts, oauth_state
from mayinsa.db import system_cursor

pytestmark = pytest.mark.postgres_only

_PW = "correct horse battery staple"
_APP_LIMIT, _ADDRESS_LIMIT, _PERSON_LIMIT = 6, 3, 9


class _Counting:
    def __init__(self) -> None:
        self.counts: Counter[str] = Counter()

    def eval(self, _script, _keys, key, _ttl):
        self.counts[key] += 1
        return self.counts[key]

    def get(self, key):
        return self.counts[key] or None

    def ping(self):
        return True


@pytest.fixture()
def counted(db, monkeypatch):
    from starlette.testclient import TestClient

    for key, value in {"API_TOKEN": "shared-address-token", "DOMAIN": "localhost",
                       "JWT_SECRET": "shared-address-secret", "RATE_LIMIT_PER_MIN": str(_APP_LIMIT),
                       "IP_RATE_LIMIT_PER_MIN": str(_ADDRESS_LIMIT),
                       "PERSON_RATE_LIMIT_PER_MIN": str(_PERSON_LIMIT)}.items():
        monkeypatch.setenv(key, value)
    config.get_settings.cache_clear()
    now = time.time()
    counting = _Counting()
    monkeypatch.setattr(ratelimit, "_client", lambda: counting)
    monkeypatch.setattr(ratelimit, "_cooldown_until", 0.0)
    monkeypatch.setattr(ratelimit.time, "time", lambda: now)  # one minute for all of it
    from mayinsa.interfaces.http_api import create_app

    with TestClient(create_app()) as client:
        yield client, counting
    config.get_settings.cache_clear()


@pytest.fixture()
def two_people(counted):
    from mayinsa.interfaces import oauth

    app = "app-" + uuid.uuid4().hex
    people = [accounts.create_user(f"shared-{uuid.uuid4().hex}@example.com", _PW) for _ in range(2)]
    for person in people:
        oauth_state.approve(person["id"], app)
    yield app, people, [oauth.mint_access_token(app, p["id"])[0] for p in people]
    with system_cursor() as cur:
        cur.execute("DELETE FROM fg_users WHERE id = ANY(%s::uuid[])", ([p["id"] for p in people],))


def _ask(client, token: str) -> int:
    return client.get("/v1/projects", headers={"Authorization": f"Bearer {token}"}).status_code


def test_one_busy_person_holds_nobody_else_up(counted, two_people):
    client, counting = counted
    _app, people, (busy, other) = two_people
    assert [_ask(client, busy) for _ in range(_APP_LIMIT + 2)] == [200] * _APP_LIMIT + [429] * 2
    assert _ask(client, other) == 200
    assert not any(busy in key or other in key for key in counting.counts)
    assert sum(people[0]["id"] in key for key in counting.counts) == 1


def test_a_new_sign_in_of_the_same_app_brings_no_new_room(counted, two_people):
    from mayinsa.interfaces import oauth

    client, _ = counted
    app, people, (busy, _other) = two_people
    for _ in range(_APP_LIMIT):
        _ask(client, busy)
    assert _ask(client, oauth.mint_access_token(app, people[0]["id"], "mcp again")[0]) == 429


def test_made_up_ones_count_for_the_address_and_leave_signed_in_apps_alone(counted, two_people):
    client, _ = counted
    _app, _people, (signed_in, _other) = two_people
    guesses = [_ask(client, f"made-up-{n}") for n in range(_ADDRESS_LIMIT + 2)]
    assert guesses == [401] * _ADDRESS_LIMIT + [429] * 2
    forged = signed_in[:-4] + ("AAAA" if signed_in[-4:] != "AAAA" else "BBBB")
    assert _ask(client, forged) == 429
    assert _ask(client, signed_in) == 200


def _open(client, cookie: str) -> int:
    from mayinsa.interfaces import sessions

    return client.get("/app", headers={"Cookie": f"{sessions.SESSION_COOKIE}={cookie}"},
                      follow_redirects=False).status_code


def test_a_signed_in_browser_counts_for_its_person_not_for_the_address(counted, two_people):
    from mayinsa.interfaces import sessions

    client, counting = counted
    _app, people, _tokens = two_people
    busy, other = (sessions.mint_session(p["id"]) for p in people)
    answers = [_open(client, busy) for _ in range(_PERSON_LIMIT + 2)]
    assert 429 not in answers[:_PERSON_LIMIT] and answers[_PERSON_LIMIT:] == [429] * 2
    assert _open(client, sessions.mint_session(people[0]["id"])) == 429  # another browser of theirs
    assert _open(client, other) != 429
    assert not any(":ip:" in key for key in counting.counts)


def test_a_made_up_sign_in_counts_for_the_address(counted, two_people):
    from mayinsa.interfaces import sessions

    client, _ = counted
    real = sessions.mint_session(two_people[1][0]["id"])
    forged = real[:-6] + ("AAAAAA" if real[-6:] != "AAAAAA" else "BBBBBB")
    answers = [_open(client, forged) for _ in range(_ADDRESS_LIMIT + 1)]
    assert 429 not in answers[:_ADDRESS_LIMIT] and answers[-1] == 429
    assert _open(client, real) != 429


def test_only_a_renewal_that_failed_counts_against_the_address(counted, two_people):
    from mayinsa.interfaces import oauth

    client, _ = counted
    app, people, _tokens = two_people

    def renew(token: str) -> tuple[int, str]:
        got = client.post("/token", data={"grant_type": "refresh_token", "refresh_token": token,
                                          "client_id": app})
        return got.status_code, got.json().get("refresh_token", "")

    token = oauth._mint_refresh(app, people[0]["id"], "mcp")
    for _ in range(_ADDRESS_LIMIT + 3):
        status, token = renew(token)
        assert status == 200
    assert [renew(f"made-up-{n}")[0] for n in range(_ADDRESS_LIMIT + 2)] == \
        [400] * _ADDRESS_LIMIT + [429] * 2


def test_failed_renewals_are_counted_here_while_redis_is_away(monkeypatch):
    class Away:
        def eval(self, *_):
            raise ConnectionError("redis down")

        def get(self, _key):
            raise ConnectionError("redis down")

    monkeypatch.setattr(ratelimit, "_client", lambda: Away())
    monkeypatch.setattr(ratelimit, "_cooldown_until", 0.0)
    monkeypatch.setattr(ratelimit, "_tries", (0, Counter()))
    assert not ratelimit.tries_used_up("203.0.113.7")
    for _ in range(20):
        ratelimit.allow_auth_ip("203.0.113.7")
    assert ratelimit.tries_used_up("203.0.113.7")
    assert not ratelimit.tries_used_up("203.0.113.8")
