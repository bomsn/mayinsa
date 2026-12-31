"""Best-effort atomic rate limiting via Redis. No-op unless REDIS_URL is set.

Keys are namespaced with a ``mayinsa:`` prefix. A Redis outage never blocks requests
(fail-open with a brief per-process cooldown so dead sockets never stall workers), except
that each process then counts sign-in tries itself: guessing must not become free.
"""

from __future__ import annotations

import ipaddress
import threading
import time
from collections import Counter
from collections.abc import Callable
from typing import Any

from .config import get_settings
from .core import faults
from .names import APP

_COOLDOWN_SECONDS = 30.0
_cooldown_until = 0.0
_CLIENTS_LOCK = threading.Lock()
_CLIENTS: dict[str, object] = {}
# Sign-in tries this process counted while Redis was away: the minute, and tries per address.
_TRIES_LOCK = threading.Lock()
_tries: tuple[int, Counter[str]] = (0, Counter())
_MAX_ADDRESSES = 10_000

# Atomic INCR + EXPIRE on first hit so a crash between INCR and EXPIRE can never strand
# a persistent key with TTL -1.
_INCR_EXPIRE_LUA = """
local current = redis.call('INCR', KEYS[1])
if current == 1 then
    redis.call('EXPIRE', KEYS[1], tonumber(ARGV[1]))
end
return current
"""


def _client_for_url(url: str):
    with _CLIENTS_LOCK:
        cached = _CLIENTS.get(url)
    if cached is not None:
        return cached
    try:
        import redis

        client = redis.Redis.from_url(
            url,
            socket_connect_timeout=0.2,
            socket_timeout=0.2,
        )
    except Exception as e:
        faults.report(faults.Fault.LIMIT_NOT_COUNTED, e)
        return None
    with _CLIENTS_LOCK:
        if len(_CLIENTS) >= 4:
            _CLIENTS.clear()
        _CLIENTS[url] = client
    return client


def _client():
    url = get_settings().redis_url
    if not url:
        return None
    return _client_for_url(url)


def _clear_client_cache() -> None:
    global _cooldown_until
    with _CLIENTS_LOCK:
        _CLIENTS.clear()
        _cooldown_until = 0.0


_client.cache_clear = _clear_client_cache


def reachable() -> bool:
    """Whether Redis answers now, asked afresh (the cooldown is about sparing requests)."""
    client = _client()
    if client is None:
        return False
    import redis

    try:
        return bool(client.ping())
    except (redis.RedisError, OSError):
        return False


def _address(ip: str) -> str:
    """Who an address stands for: a home or a rented server gets a whole IPv6 /64, so its
    single addresses are as good as free."""
    try:
        parsed = ipaddress.ip_address(ip)
    except ValueError:
        return ip or "unknown"
    if parsed.version == 6 and parsed.ipv4_mapped is None:
        return str(ipaddress.ip_network((parsed, 64), strict=False))
    return ip


def _count_here(identity: str, limit: int) -> bool:
    global _tries
    minute = int(time.time() // 60)
    with _TRIES_LOCK:
        if _tries[0] != minute or len(_tries[1]) >= _MAX_ADDRESSES:
            _tries = (minute, Counter())
        _tries[1][identity] += 1
        return _tries[1][identity] <= limit


def _counted_here(identity: str) -> int:
    with _TRIES_LOCK:
        return _tries[1].get(identity, 0) if _tries[0] == int(time.time() // 60) else 0


def _key(bucket: str, identity: str) -> str:
    """This minute's. Namespaced: REDIS_URL may name a Redis other applications share."""
    return f"{APP}:rl:{bucket}:{identity}:{int(time.time() // 60)}"


def _from_redis(ask: Callable[[], Any]) -> int | None:
    """The count it answers; None while it is away, and then it is left alone for a while."""
    global _cooldown_until
    if time.monotonic() < _cooldown_until:
        return None
    try:
        return int(ask() or 0)
    except Exception as e:
        faults.report(faults.Fault.LIMIT_NOT_COUNTED, e)
        _cooldown_until = time.monotonic() + _COOLDOWN_SECONDS
        return None


def _under_limit(client, bucket: str, identity: str, limit: int,
                 without_redis=lambda identity, limit: True) -> bool:
    if limit <= 0:
        return True
    key = _key(bucket, identity)

    def one_more():
        if hasattr(client, "eval"):
            return client.eval(_INCR_EXPIRE_LUA, 1, key, 90)
        count = int(client.incr(key))
        if count == 1:
            client.expire(key, 90)
        return count

    count = _from_redis(one_more)
    return without_redis(identity, limit) if count is None else count <= limit


def allow(identity: str) -> bool:
    """What one connected app may ask (RATE_LIMIT_PER_MIN). No-op without Redis or a limit."""
    client = _client()
    if client is None:
        return True
    return _under_limit(client, "tok", identity, get_settings().rate_limit_per_min)


def allow_ip(ip: str) -> bool:
    """What one address may ask before it is known who asks (IP_RATE_LIMIT_PER_MIN), so making up
    a new key for each request buys nothing."""
    client = _client()
    if client is None:
        return True
    return _under_limit(client, "ip", _address(ip), get_settings().ip_rate_limit_per_min)


def allow_person(user_id: str) -> bool:
    """What one signed-in person's browsers may ask (PERSON_RATE_LIMIT_PER_MIN). A page asks for
    several things at once and again while it is open, far more than a stranger ever needs."""
    client = _client()
    if client is None:
        return True
    return _under_limit(client, "person", user_id, get_settings().person_rate_limit_per_min)


def _tries_a_minute() -> int:
    ip_limit = get_settings().ip_rate_limit_per_min
    return min(20, ip_limit) if ip_limit > 0 else 20


def allow_auth_ip(ip: str) -> bool:
    """Tighter per-IP throttle on auth-sensitive endpoints (login, signup, reset, resend)."""
    client = _client()
    if client is None:
        return True
    return _under_limit(client, "auth", _address(ip), _tries_a_minute(), _count_here)


def tries_used_up(ip: str) -> bool:
    """Whether this address may not try again this minute. Counts nothing: for an address many
    people share, where only a try that failed is counted (``allow_auth_ip``)."""
    client, who = _client(), _address(ip)
    if client is None:
        return False
    count = _from_redis(lambda: client.get(_key("auth", who)))
    return (_counted_here(who) if count is None else count) >= _tries_a_minute()
