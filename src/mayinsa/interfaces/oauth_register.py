"""How an app makes itself known before it asks to be connected (RFC 7591)."""

from __future__ import annotations

import asyncio
import functools
import json
import secrets
import time
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..core import oauth_state
from .oauth_discovery import SCOPE, cors

router = APIRouter()
clients = oauth_state.Store("client")
_MAX_CLIENTS = 5000
_MAX_CLIENT_NAME = 200


def valid_redirect_uri(uri: str) -> bool:
    """https to any host, or http only to a real loopback host. Parsed via urlsplit
    (not str.startswith) so `http://localhost.evil.com` and `http://localhost@evil.com`
    -- which both pass a naive prefix check -- are correctly rejected. Also rejects
    control chars (CR/LF/NUL/tab), fragments, userinfo, and overly long URIs."""
    if not isinstance(uri, str) or not uri or len(uri) > 2048:
        return False
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in uri):
        return False
    try:
        u = urlsplit(uri)
    except ValueError:
        return False
    if u.fragment or u.username is not None or u.password is not None:
        return False
    if u.scheme == "https":
        return bool(u.hostname)
    if u.scheme == "http":
        return u.hostname in ("localhost", "127.0.0.1", "::1")
    return False


def has_nul(value: Any) -> bool:
    if isinstance(value, str):
        return "\x00" in value
    if isinstance(value, list):
        return any(has_nul(v) for v in value)
    if isinstance(value, dict):
        return any(has_nul(k) or has_nul(v) for k, v in value.items())
    return False


@functools.lru_cache(maxsize=1024)
def registered_name(client_id: str) -> str:
    """The name a client registered with ("" if none). Registrations are never renamed,
    so it is read once per client per process."""
    return str((clients.get(client_id) or {}).get("client_name") or "")


@router.post("/register")
async def register(request: Request):
    # RFC 7591 3.2.2: metadata the server can't read is the client's error, said as one
    # (an empty, non-JSON, or NaN/Infinity body must not raise 500 or enter Postgres jsonb)
    def _reject_nonfinite(_val: str) -> None:
        raise ValueError("non-finite JSON constant")

    try:
        raw = await request.body()
        body = json.loads(raw.decode("utf-8"), parse_constant=_reject_nonfinite)
    except (ValueError, UnicodeDecodeError):
        return cors(JSONResponse({"error": "invalid_client_metadata",
                                   "error_description": "the body must be a JSON object"},
                                  status_code=400))
    return await asyncio.to_thread(_register, body)


def _register(body):
    oauth_state.sweep()
    if len(clients) >= _MAX_CLIENTS:
        if clients.evict_oldest() <= 0 or len(clients) >= _MAX_CLIENTS:
            return cors(JSONResponse({"error": "temporarily_unavailable"}, status_code=503))
    if not isinstance(body, dict) or has_nul(body):
        return cors(JSONResponse({"error": "invalid_client_metadata"}, status_code=400))
    redirect_uris = body.get("redirect_uris") or []
    if not isinstance(redirect_uris, list) or not redirect_uris or len(redirect_uris) > 20:
        return cors(JSONResponse(
            {"error": "invalid_redirect_uri",
             "error_description": "at least one redirect_uri is required"}, status_code=400))
    for uri in redirect_uris:
        if not valid_redirect_uri(uri):
            return cors(JSONResponse(
                {"error": "invalid_redirect_uri",
                 "error_description": f"redirect_uri must be https or loopback: {uri}"}, status_code=400))
    grant_types = body.get("grant_types") or ["authorization_code", "refresh_token"]
    response_types = body.get("response_types") or ["code"]
    scope = body.get("scope", SCOPE)
    if (not isinstance(grant_types, list) or len(grant_types) > 10
            or not all(isinstance(g, str) and len(g) <= 64 for g in grant_types)
            or not isinstance(response_types, list) or len(response_types) > 10
            or not all(isinstance(r, str) and len(r) <= 64 for r in response_types)
            or not isinstance(scope, str) or len(scope) > 200):
        return cors(JSONResponse({"error": "invalid_client_metadata"}, status_code=400))
    client_id = secrets.token_urlsafe(16)
    client = {
        "client_id": client_id,
        "redirect_uris": redirect_uris,
        "token_endpoint_auth_method": "none",
        "grant_types": grant_types,
        "response_types": response_types,
        "client_name": str(body.get("client_name") or "")[:_MAX_CLIENT_NAME],
        "scope": scope,
    }
    clients[client_id] = client
    return cors(JSONResponse({**client, "client_id_issued_at": int(time.time())}, status_code=201))
