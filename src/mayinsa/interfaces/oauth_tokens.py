"""What an app gets for its code, and later for its renewal token (OAuth 2.1 token endpoint)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import time

import jwt
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from .. import ratelimit
from ..config import get_settings
from ..core import accounts, oauth_state, workspaces
from ..identity import same_secret
from . import entrance, notices
from .oauth_discovery import SCOPE as _SCOPE
from .oauth_discovery import cors as _cors
from .oauth_discovery import resource as _resource
from .oauth_register import clients as _clients
from .oauth_register import registered_name as _registered_name
from .sessions import issuer as _issuer
from .sessions import jwt_key as _jwt_key

router = APIRouter()
renewals = oauth_state.Store("refresh")
_REFRESH_TTL = oauth_state.UNUSED_DAYS * 24 * 3600


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _no_store_cors(resp):
    resp.headers["Cache-Control"] = "no-store"
    return _cors(resp)


def mint_access_token(
    client_id: str, sub: str, scope: str = _SCOPE, *, session_version: int = 1,
    held: str | None = None,
) -> tuple[str, int]:
    s = get_settings()
    ttl = s.oauth_access_ttl
    now = int(time.time())
    claims = {
        "iss": _issuer(), "aud": _resource(), "sub": sub,
        "client_id": client_id, "scope": scope, "sv": session_version,
        "iat": now, "exp": now + ttl, "held": held,
    }
    # The connector's registered name travels in the token, so each request can say
    # which client a write came through without a lookup. It is the name the client
    # registered (declared, like origin), shown to the user on the consent page.
    # Always present (empty when none was registered), so reading a token never needs
    # the registry.
    claims["client_name"] = _registered_name(client_id)
    return jwt.encode(claims, _jwt_key(), algorithm="HS256"), ttl


@router.post("/token")
async def token(request: Request):
    """The apps of many people renew from one address, so what succeeds is not held against it."""
    address = request.client.host if request.client else "unknown"
    if await asyncio.to_thread(ratelimit.tries_used_up, address):
        return notices.answer(notices.TOO_MANY, request.scope)
    form = await request.form()
    answer = await asyncio.to_thread(_token, form)
    if answer.status_code == 400:
        await asyncio.to_thread(ratelimit.allow_auth_ip, address)
    return answer


def _form_str(form, key: str, default: str = "") -> str | None:
    val = form.get(key)
    if val is None:
        return default
    if not isinstance(val, str) or "\x00" in val:
        return None
    return val


def _refused(error: str, description: str | None = None) -> Response:
    body = {"error": error} | ({"error_description": description} if description else {})
    return _no_store_cors(JSONResponse(body, status_code=400))


def _tokens(client_id: str, sub: str, scope: str, version: int, refresh: str) -> Response:
    access, ttl = mint_access_token(client_id, sub, scope, session_version=version,
                                    held=entrance.now().app_secret.inside(refresh))
    return _no_store_cors(JSONResponse({
        "access_token": access, "token_type": "Bearer", "expires_in": ttl,
        "refresh_token": refresh, "scope": scope,
    }))


def _still_connected(held: dict) -> dict | None:
    """The account behind a code or renewal token: active, with the password it had then, and
    the app still connected."""
    user = accounts.get_user(held.get("sub") or "")
    if not user or not user["is_active"]:
        return None
    version = held.get("sv")
    if (version if version is not None else 1) != user["session_version"]:
        return None
    return user if oauth_state.approved(user["id"], held["client_id"]) else None


def _token(form):
    oauth_state.sweep()
    grant, client_id = _form_str(form, "grant_type", ""), _form_str(form, "client_id", "")
    if grant is None or client_id is None:
        return _refused("invalid_request")
    if grant == "authorization_code":
        return _spend_code(form, client_id)
    if grant == "refresh_token":
        return _renew(form, client_id)
    return _refused("unsupported_grant_type")


def _spend_code(form, client_id: str) -> Response:
    code = _form_str(form, "code", "")
    verifier = _form_str(form, "code_verifier", "")
    redir = _form_str(form, "redirect_uri", "")
    if code is None or verifier is None or redir is None:
        return _refused("invalid_request")
    c = oauth_state.use_code(code)
    if not c:
        oauth_state.end_if_stolen(code)
        return _refused("invalid_grant")
    if client_id != c["client_id"]:
        return _refused("invalid_grant")
    if c.get("redirect_uri") and redir != c["redirect_uri"]:
        return _refused("invalid_grant", "redirect_uri mismatch")
    # PKCE S256: BASE64URL(SHA256(verifier)) == code_challenge
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    if not verifier or not same_secret(c["code_challenge"] or "", challenge):
        return _refused("invalid_grant", "PKCE failed")
    user = _still_connected(c)
    if user is None:
        return _refused("invalid_grant")
    scope, version = c.get("scope", _SCOPE), user["session_version"]
    held = entrance.now().app_secret.unlock(c["held"], code, client_id) if c.get("held") else None
    return _tokens(client_id, user["id"], scope, version,
                   mint_renewal(client_id, user["id"], scope, session_version=version, held=held))


def _lost(user_id: str, client_id: str) -> None:
    """The sign-in of an app ended and nobody chose that."""
    workspace_id = workspaces.personal_id(user_id)
    if workspace_id:
        name = (_clients.get(client_id) or {}).get("client_name")
        entrance.now().turned_away(workspace_id, name, by_choice=False)


def _renew(form, client_id: str) -> Response:
    rt = _form_str(form, "refresh_token", "")
    if rt is None:
        return _refused("invalid_request")
    way_in = entrance.now()
    secret = way_in.app_secret.inside(rt)
    held = renewals.get(rt) or oauth_state.renew_again(rt, client_id)
    if not held:
        ended = oauth_state.end_if_stolen(rt)
        if ended:
            _lost(*ended)
        return _refused("invalid_grant")
    user = _still_connected(held)
    if user is None or held["client_id"] != client_id:
        return _refused("invalid_grant")
    if not way_in.opens_for(oauth_state.approved(user["id"], client_id) or "", secret):
        _lost(user["id"], client_id)
        return _refused("invalid_grant")
    scope, version = held.get("scope", _SCOPE), user["session_version"]
    replacement = way_in.app_secret.renewal(secret)
    if not oauth_state.rotate_refresh(rt, client_id, replacement):
        # Spent already: by another window of the app, which may be asking in this very moment.
        if not (held.get("renews") or oauth_state.renew_again(rt, client_id)):
            return _refused("invalid_grant")
        replacement = mint_renewal(client_id, user["id"], scope, session_version=version, held=secret)
    return _tokens(client_id, user["id"], scope, version, replacement)


def mint_renewal(client_id: str, sub: str, scope: str, *, session_version: int = 1,
                  held: str | None = None) -> str:
    app_secret = entrance.now().app_secret
    rt = app_secret.renewal(held or app_secret.new())
    renewals[rt] = {"client_id": client_id, "sub": sub, "scope": scope,
                    "sv": session_version, "exp": time.time() + _REFRESH_TTL}
    return rt
