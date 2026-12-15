"""Best-effort atomic rate limiting via Redis. No-op unless REDIS_URL is set.

Keys are namespaced with a ``mayinsa:`` prefix. A Redis outage never blocks requests
(fail-open with a brief per-process cooldown so dead sockets never stall workers).
"""

from __future__ import annotations

import threading
import time

from .config import get_settings
from .names import APP

_COOLDOWN_SECONDS = 30.0
_cooldown_until = 0.0
_CLIENTS_LOCK = threading.Lock()
_CLIENTS: dict[str, object] = {}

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
    except Exception:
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


def _under_limit(client, bucket: str, identity: str, limit: int) -> bool:
    global _cooldown_until
    if limit <= 0:
        return True
    now = time.monotonic()
    if now < _cooldown_until:
        return True
    window = int(time.time() // 60)
    # namespaced: REDIS_URL may name a Redis other applications share
    key = f"{APP}:rl:{bucket}:{identity}:{window}"
    try:
        if hasattr(client, "eval"):
            count = int(client.eval(_INCR_EXPIRE_LUA, 1, key, 90))
        else:
            count = int(client.incr(key))
            if count == 1:
                client.expire(key, 90)
        return count <= limit
    except Exception:
        _cooldown_until = time.monotonic() + _COOLDOWN_SECONDS
        return True  # fail-open


def allow(identity: str) -> bool:
    """Per-token quota (RATE_LIMIT_PER_MIN). No-op without Redis or a limit."""
    client = _client()
    if client is None:
        return True
    return _under_limit(client, "tok", identity, get_settings().rate_limit_per_min)


def allow_ip(ip: str) -> bool:
    """Per-IP floor (IP_RATE_LIMIT_PER_MIN), independent of the shared token, so a
    single leaked/rotated Authorization header cannot defeat throttling."""
    client = _client()
    if client is None:
        return True
    return _under_limit(client, "ip", ip or "unknown", get_settings().ip_rate_limit_per_min)


def allow_auth_ip(ip: str) -> bool:
    """Tighter per-IP throttle on auth-sensitive endpoints (login, signup, reset, resend)."""
    client = _client()
    if client is None:
        return True
    ip_limit = get_settings().ip_rate_limit_per_min
    limit = min(20, ip_limit) if ip_limit > 0 else 20
    return _under_limit(client, "auth", ip or "unknown", limit)
