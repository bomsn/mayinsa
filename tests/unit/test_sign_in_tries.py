"""How sign-in tries are counted: by the network a visitor holds, and also while Redis is away."""

from __future__ import annotations

import dataclasses
from collections import Counter

import pytest
import redis

from mayinsa import ratelimit


class _Away:
    """A Redis that can't be reached."""

    def eval(self, *_args):
        raise redis.ConnectionError("refused")


@pytest.fixture()
def redis_is_away(monkeypatch):
    monkeypatch.setattr(ratelimit, "_client", lambda: _Away())
    monkeypatch.setattr(ratelimit, "_cooldown_until", 0.0)
    monkeypatch.setattr(ratelimit, "_tries", (0, Counter()))
    monkeypatch.setattr(ratelimit.time, "time", lambda: 1_700_000_000.0)  # one minute for all


def test_a_whole_ipv6_network_counts_as_one_visitor():
    one, same, other = "2001:db8:1:2::1", "2001:db8:1:2:ffff::9", "2001:db8:1:3::1"
    assert ratelimit._address(one) == ratelimit._address(same) == "2001:db8:1:2::/64"
    assert ratelimit._address(other) != ratelimit._address(one)


@pytest.mark.parametrize("ip", ["203.0.113.9", "::ffff:203.0.113.9", "not an address"])
def test_any_other_address_counts_as_itself(ip):
    assert ratelimit._address(ip) == ip


def test_an_address_that_is_missing_is_counted_too():
    assert ratelimit._address("") == "unknown"


def test_guessing_stays_limited_while_redis_is_away(redis_is_away):
    answers = [ratelimit.allow_auth_ip("203.0.113.9") for _ in range(25)]
    assert answers == [True] * 20 + [False] * 5
    assert ratelimit.allow_auth_ip("203.0.113.10")  # someone else is not held up


def test_ordinary_requests_are_never_refused_while_redis_is_away(redis_is_away, monkeypatch):
    limits = dataclasses.replace(ratelimit.get_settings(), ip_rate_limit_per_min=1,
                                 rate_limit_per_min=1)
    monkeypatch.setattr(ratelimit, "get_settings", lambda: limits)
    assert all(ratelimit.allow_ip("203.0.113.9") and ratelimit.allow("a") for _ in range(5))


def test_counting_never_grows_without_end(redis_is_away, monkeypatch):
    monkeypatch.setattr(ratelimit, "_MAX_ADDRESSES", 50)
    for n in range(500):
        ratelimit.allow_auth_ip(f"203.0.{n // 250}.{n % 250}")
    assert len(ratelimit._tries[1]) <= 50
