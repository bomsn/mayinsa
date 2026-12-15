"""OAuth 2.1 for remote MCP connectors (ChatGPT, Claude Desktop/web/cowork).

Those hosted clients run the MCP Authorization flow (OAuth 2.1 + PKCE + discovery)
instead of sending a static bearer. First-party accounts authenticate users and
issue short-lived JWTs bound to the MCP resource. Claude Code keeps using the
static bearer; the middleware accepts either.

Implemented at the FastAPI ROOT (not under /mcp) so the .well-known URLs land exactly
where clients look. OAuth state is persisted in Postgres so deployments and worker
changes do not force reconnection. Opaque credentials are stored only as hashes.
"""

from __future__ import annotations

import asyncio
import base64
import functools
import hashlib
import hmac
import html
import json
import logging
import secrets
import smtplib
import time
import uuid
from typing import Any
from urllib.parse import quote, urlsplit

import jwt
from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from .. import names
from ..config import get_settings
from ..core import accounts, agent_keys, mailer, oauth_state, service
from ..core.errors import EmailNotVerified, MemError
from ..identity import Caller

logger = logging.getLogger(names.APP)
router = APIRouter()

_clients = oauth_state.Store("client")
_codes = oauth_state.Store("code", ttl=300)
_refresh = oauth_state.Store("refresh")

_SCOPE = "mcp"
_MAX_CLIENTS = 5000
_MAX_PENDING = 5000
_MAX_CODES = 5000
_MAX_CLIENT_NAME = 200
_CODE_TTL = 300
_PENDING_TTL = 600
_REFRESH_TTL = 30 * 24 * 3600  # 30 days absolute lifetime for a refresh token

# Hardening for the browser-facing auth pages: no external scripts/resources, no framing.
# `style-src 'unsafe-inline'` allows the single inline <style> block; `default-src 'none'`
# blocks script/img/fetch, so an escaped-or-not client_name can't execute or exfiltrate.
# NOTE: deliberately NO `form-action` — the login/consent forms POST here and we 302 to the
# external OAuth callback (claude.ai/chatgpt.com/…); browsers enforce form-action across the
# redirect chain, so pinning it to 'self' would block the entire OAuth flow. XSS is already
# closed by html.escape + `default-src 'none'`; form-action would add nothing but breakage.
_SEC_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'"
    ),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


def _html(body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(body, status_code=status, headers=_SEC_HEADERS)


def _valid_redirect_uri(uri: str) -> bool:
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


def _evict_oldest(store) -> int:
    return store.evict_oldest()


def _has_nul(value: Any) -> bool:
    if isinstance(value, str):
        return "\x00" in value
    if isinstance(value, list):
        return any(_has_nul(v) for v in value)
    if isinstance(value, dict):
        return any(_has_nul(k) or _has_nul(v) for k, v in value.items())
    return False


def _sweep() -> None:
    oauth_state.sweep()


def _issuer() -> str:
    d = (get_settings().domain or "localhost").strip().lower().rstrip("/")
    host = urlsplit(f"//{d}").hostname
    scheme = "http" if host in ("localhost", "127.0.0.1", "::1", None) else "https"
    return f"{scheme}://{d}"


def _public_base_url(request: Request) -> str:
    iss = _issuer()
    if iss.startswith("https://"):
        return iss
    return str(request.base_url).rstrip("/")


def _origins(request: Request) -> set[str]:
    iss = _issuer()
    if iss.startswith("https://"):
        return {iss}
    return {iss, str(request.base_url).rstrip("/")}


def _same_origin_ok(request: Request) -> bool:
    origin = request.headers.get("origin")
    if origin and origin not in _origins(request):
        return False
    if request.headers.get("sec-fetch-site") == "cross-site":
        return False
    return True


def _resource() -> str:
    return f"{_issuer()}/mcp"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _jwt_key() -> bytes:
    # Derive a fixed 32-byte HMAC key from the configured secret so any secret length
    # is cryptographically adequate for HS256 (RFC 7518 §3.2).
    return hashlib.sha256(get_settings().jwt_secret.encode()).digest()


def _cors(resp):
    # claude.ai / chatgpt.com fetch the discovery + token endpoints from the browser.
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return resp


def _no_store_cors(resp):
    resp.headers["Cache-Control"] = "no-store"
    return _cors(resp)


# --------------------------------------------------------------------------- JWT
def mint_access_token(
    client_id: str, sub: str, scope: str = _SCOPE, *, session_version: int = 1,
) -> tuple[str, int]:
    s = get_settings()
    ttl = s.oauth_access_ttl
    now = int(time.time())
    claims = {
        "iss": _issuer(), "aud": _resource(), "sub": sub,
        "client_id": client_id, "scope": scope, "sv": session_version,
        "iat": now, "exp": now + ttl,
    }
    # The connector's registered name travels in the token, so each request can say
    # which client a write came through without a lookup. It is the name the client
    # registered (declared, like origin), shown to the user on the consent page.
    # Always present (empty when none was registered), so reading a token never needs
    # the registry.
    claims["client_name"] = _registered_name(client_id)
    return jwt.encode(claims, _jwt_key(), algorithm="HS256"), ttl


@functools.lru_cache(maxsize=1024)
def _registered_name(client_id: str) -> str:
    """The name a client registered with ("" if none). Registrations are never renamed,
    so it is read once per client per process: a token minted before tokens carried the
    name costs one lookup, not one per request, on the event loop's thread."""
    return str((_clients.get(client_id) or {}).get("client_name") or "")


# Named for the product: on a development host every app on localhost shares one cookie
# jar whatever its port, and a bare "session" would be overwritten by another app's.
_SESSION_COOKIE = f"{names.APP}_session"
# Small clock-skew leeway (seconds) for PyJWT's iat/exp checks so a tiny NTP or VM
# backward clock step right after login or token minting never rejects a fresh session.
_JWT_LEEWAY = 30


def mint_session(user_id: str, session_version: int = 1) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "typ": "session", "sub": user_id, "sv": session_version,
            "iat": now, "exp": now + get_settings().session_ttl,
        },
        _jwt_key(), algorithm="HS256",
    )


def session_user_claims(token: str | None) -> dict[str, Any] | None:
    if not token:
        return None
    try:
        c = jwt.decode(token, _jwt_key(), algorithms=["HS256"], leeway=_JWT_LEEWAY)
        return c if c.get("typ") == "session" and c.get("sub") else None
    except Exception:
        return None


def session_user_id(token: str | None) -> str | None:
    c = session_user_claims(token)
    return c.get("sub") if c else None


def verify_jwt(token: str) -> dict | None:
    try:
        return jwt.decode(token, _jwt_key(), algorithms=["HS256"],
                          audience=_resource(), issuer=_issuer(), leeway=_JWT_LEEWAY)
    except Exception:
        return None


def bearer_caller(token: str) -> Caller | None:
    """The caller behind `token` (the static shared secret, a hosted per-agent key, OR a
    valid issued JWT), or None when it is none of those. The credential's subject, user
    tenant id, session version, client approval, agent handle, defaults, and client are
    checked so writes stay scoped and attributed accurately."""
    s = get_settings()
    if s.api_token and hmac.compare_digest(token, s.api_token):
        op_uid = s.operator_user_id or (
            accounts.default_operator_user_id() if not s.uses_sqlite else None
        )
        if op_uid is None and not s.uses_sqlite and accounts.count_users() > 0:
            return None
        return Caller(actor="token", user_id=op_uid)
    if not s.uses_sqlite and agent_keys.is_agent_key(token):
        return agent_keys.authenticate(token)
    if not s.oauth_active:  # no OAuth served (disabled, or a SQLite store): no tokens issued
        return None
    claims = verify_jwt(token)
    if claims is None:
        return None
    sub = claims.get("sub")
    if not isinstance(sub, str):
        return None
    try:
        uuid.UUID(sub)
    except ValueError:
        return None
    user = accounts.get_user(sub)
    if not user or not user["is_active"]:
        return None
    token_sv = claims.get("sv")
    if (token_sv if token_sv is not None else 1) != user.get("session_version", 1):
        return None
    # "<registered name> (<client id>)": the name says which connector a write came
    # through, the id which registration (names are chosen by the client and not unique,
    # and revocation acts on the id). A token minted before tokens carried the name
    # (they expire within OAUTH_ACCESS_TTL) has it looked up once per client.
    cid = claims.get("client_id")
    if cid and not oauth_state.approved(sub, cid):
        return None
    name = claims["client_name"] if "client_name" in claims else (cid and _registered_name(cid))
    client = f"{name} ({cid})" if name and cid else (name or cid)
    return Caller(actor=f"user:{sub}", user_id=sub, client=client)


# ----------------------------------------------------------------- discovery
_WELL_KNOWN_AS = "/.well-known/oauth-authorization-server"
_WELL_KNOWN_PRM = "/.well-known/oauth-protected-resource"


def _as_metadata() -> dict[str, Any]:
    iss = _issuer()
    return {
        "issuer": iss,
        "authorization_endpoint": f"{iss}/authorize",
        "token_endpoint": f"{iss}/token",
        "registration_endpoint": f"{iss}/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": [_SCOPE],
    }


def _prm_metadata() -> dict[str, Any]:
    return {
        "resource": _resource(),
        "authorization_servers": [_issuer()],
        "scopes_supported": [_SCOPE],
        "bearer_methods_supported": ["header"],
    }


@router.get(_WELL_KNOWN_AS)
async def as_metadata():
    return _cors(JSONResponse(_as_metadata()))


# Serve PRM at the root AND the RFC 9728 path-inserted form (clients differ).
@router.get(_WELL_KNOWN_PRM)
@router.get(_WELL_KNOWN_PRM + "/mcp")
async def prm_metadata():
    return _cors(JSONResponse(_prm_metadata()))


@router.options(_WELL_KNOWN_AS)
@router.options(_WELL_KNOWN_PRM)
@router.options(_WELL_KNOWN_PRM + "/mcp")
@router.options("/register")
@router.options("/token")
async def cors_preflight():
    return _cors(JSONResponse({}))


# ----------------------------------------------------------- dynamic registration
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
        return _cors(JSONResponse({"error": "invalid_client_metadata",
                                   "error_description": "the body must be a JSON object"},
                                  status_code=400))
    return await asyncio.to_thread(_register, body)


def _register(body):
    _sweep()
    if len(_clients) >= _MAX_CLIENTS:
        if _evict_oldest(_clients) <= 0 or len(_clients) >= _MAX_CLIENTS:
            return _cors(JSONResponse({"error": "temporarily_unavailable"}, status_code=503))
    if not isinstance(body, dict) or _has_nul(body):
        return _cors(JSONResponse({"error": "invalid_client_metadata"}, status_code=400))
    redirect_uris = body.get("redirect_uris") or []
    if not isinstance(redirect_uris, list) or not redirect_uris or len(redirect_uris) > 20:
        return _cors(JSONResponse(
            {"error": "invalid_redirect_uri",
             "error_description": "at least one redirect_uri is required"}, status_code=400))
    for uri in redirect_uris:
        if not _valid_redirect_uri(uri):
            return _cors(JSONResponse(
                {"error": "invalid_redirect_uri",
                 "error_description": f"redirect_uri must be https or loopback: {uri}"}, status_code=400))
    grant_types = body.get("grant_types") or ["authorization_code", "refresh_token"]
    response_types = body.get("response_types") or ["code"]
    scope = body.get("scope", _SCOPE)
    if (not isinstance(grant_types, list) or len(grant_types) > 10
            or not all(isinstance(g, str) and len(g) <= 64 for g in grant_types)
            or not isinstance(response_types, list) or len(response_types) > 10
            or not all(isinstance(r, str) and len(r) <= 64 for r in response_types)
            or not isinstance(scope, str) or len(scope) > 200):
        return _cors(JSONResponse({"error": "invalid_client_metadata"}, status_code=400))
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
    _clients[client_id] = client
    return _cors(JSONResponse({**client, "client_id_issued_at": int(time.time())}, status_code=201))


# ------------------------------------------------------------ authorize + login/signup
_AUTH_CSS = (
    ":root{color-scheme:dark}"
    "body{font:15px/1.5 -apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;"
    "background:#0c0c0e;color:#ededf0;margin:0;min-height:100vh;display:flex;"
    "align-items:center;justify-content:center;padding:24px;box-sizing:border-box}"
    ".card{width:100%;max-width:400px;background:#16161a;border:1px solid #27272e;"
    "border-radius:12px;padding:28px;box-sizing:border-box}"
    "h1{font-size:1.25rem;font-weight:600;margin:0 0 6px;letter-spacing:-.01em}"
    ".c{color:#9a9aa6;font-size:.9rem;margin:0 0 18px}"
    ".r{color:#8a8a96;font-size:.8rem;word-break:break-all;background:#111114;"
    "border:1px solid #232329;border-radius:8px;padding:8px 10px;margin:0 0 16px}"
    "label{display:block;font-size:.82rem;color:#b8b8c4;margin:0 0 5px}"
    "input{width:100%;padding:10px 12px;font-size:.95rem;background:#111114;"
    "color:#ededf0;border:1px solid #2c2c34;border-radius:8px;margin:0 0 12px;"
    "box-sizing:border-box}"
    "input:focus{border-color:#7c7c8a;outline:none}"
    "input:focus-visible,button:focus-visible,a:focus-visible{outline:2px solid #93c5fd;outline-offset:2px}"
    "button{width:100%;padding:10px 14px;font-size:.95rem;font-weight:500;border:0;"
    "border-radius:8px;background:#e5e5e8;color:#0c0c0e;cursor:pointer;margin-top:4px}"
    "button:hover{background:#fff}"
    ".e{background:rgba(248,113,113,.1);border:1px solid rgba(248,113,113,.3);"
    "color:#f87171;font-size:.88rem;padding:9px 11px;border-radius:8px;margin:0 0 14px}"
    "a{color:#d4d4dc;text-decoration:underline;text-underline-offset:3px}"
    "a:hover{color:#fff}"
    ".alt{font-size:.86rem;margin:16px 0 0;color:#9a9aa6}"
    ".links{font-size:.82rem;margin:10px 0 0;color:#7e7e8a}"
)
_AUTH_CSS_FMT = _AUTH_CSS.replace("{", "{{").replace("}", "}}")

_PAGE = """<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<meta name=color-scheme content=dark><title>{product}</title>
<style>""" + _AUTH_CSS_FMT + """</style>
</head><body><main class=card><h1>{heading}</h1><p class=c>{sub}</p>{error}
<form method=post action="{action}"><input type=hidden name=rid value="{rid}">{name_field}
<label for=oa-email>Email</label>
<input id=oa-email type=email name=email value="{email_val}" placeholder="you@example.com" autocomplete=username autofocus required>
<label for=oa-pw>Password</label>
<input id=oa-pw type=password name=password placeholder="Password" autocomplete={pw_auto}{pw_attrs} required>
<button type=submit>{button}</button></form>
{links}<p class=alt>{alt}</p></main></body></html>"""

_CONSENT_PAGE = """<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<meta name=color-scheme content=dark><title>{product}</title>
<style>""" + _AUTH_CSS_FMT + """</style>
</head><body><main class=card><h1>Connect to {product}</h1>
<p class=c><b>{client_name}</b> wants to access your {product} memory.</p>
<p class=r>Redirects to: {redirect}</p>
<form method=post action="/oauth/consent"><input type=hidden name=rid value="{rid}">
<button type=submit>Allow &amp; connect</button></form>
<p class=alt>Signed in as <!--email_off-->{email}<!--/email_off-->.</p></main></body></html>"""

_MESSAGE_PAGE = """<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<meta name=color-scheme content=dark><title>{product}</title>
<style>""" + _AUTH_CSS_FMT + """</style>
</head><body><main class=card><h1>{heading}</h1><p class=c>{body}</p><p class=alt>{alt}</p></main></body></html>"""

_pending = oauth_state.Store("pending", ttl=_PENDING_TTL)


def _page(mode: str, rid: str, client_name: str, error: str = "", email_val: str = "") -> str:
    cn, rid = html.escape(client_name), html.escape(rid)
    err = f'<p class=e>{html.escape(error)}</p>' if error else ""
    product = html.escape(names.DISPLAY_NAME)
    ev = html.escape(email_val, quote=True)
    sub = f"<b>{cn}</b> wants to connect to your {product} memory."
    signup_on = get_settings().open_signup
    if mode == "signup":
        alt = f'Already have an account? <a href="/signup?rid={rid}&login=1">Sign in</a>'
        name_field = '<label for=oa-name>Name (optional)</label><input id=oa-name name=name placeholder="Your name">'
        return _PAGE.format(heading="Create your account", sub=sub, error=err, action="/oauth/signup",
                            rid=rid, name_field=name_field, email_val=ev,
                            button="Create account & connect", pw_auto="new-password",
                            pw_attrs=" minlength=8 maxlength=72", links="", alt=alt, product=product)
    alt = (f'New here? <a href="/signup?rid={rid}">Create an account</a>' if signup_on else "")
    links = ('<p class=links><a href="/forgot-password">Forgot password?</a> &middot; '
             '<a href="/resend-verification">Resend verification</a></p>')
    return _PAGE.format(heading=f"Sign in to {product}", sub=sub, error=err, action="/oauth/login",
                        rid=rid, name_field="", email_val=ev, button="Sign in & connect", pw_auto="current-password",
                        pw_attrs="", links=links, alt=alt, product=product)


def _consent_page(rid: str, client_name: str, redirect_uri: str, email: str) -> str:
    return _CONSENT_PAGE.format(
        product=html.escape(names.DISPLAY_NAME),
        rid=html.escape(rid), client_name=html.escape(client_name),
        redirect=html.escape(redirect_uri), email=html.escape(email))


def _status_page(heading: str, body: str, alt: str = "", status: int = 400) -> HTMLResponse:
    return _html(_MESSAGE_PAGE.format(
        product=html.escape(names.DISPLAY_NAME),
        heading=html.escape(heading),
        body=html.escape(body),
        alt=alt,
    ), status)


def _issue_code(
    request: Request, p: dict, sub: str, set_session: bool, *, session_version: int = 1,
):
    """Create an auth code bound to the user, redirect to the client, and (optionally)
    set the session cookie so future connects are zero-click."""
    if len(_codes) >= _MAX_CODES:
        _evict_oldest(_codes)
    code = secrets.token_urlsafe(32)
    _codes[code] = {**p, "sub": sub, "sv": session_version, "exp": time.time() + _CODE_TTL}
    sep = "&" if "?" in p["redirect_uri"] else "?"
    url = f"{p['redirect_uri']}{sep}code={code}"
    if p.get("state"):
        url += f"&state={quote(str(p['state']), safe='')}"
    resp = RedirectResponse(url, status_code=302)
    if set_session:
        resp.set_cookie(_SESSION_COOKIE, mint_session(sub, session_version),
                        max_age=get_settings().session_ttl,
                        httponly=True, secure=_issuer().startswith("https"), samesite="lax", path="/")
    return resp


@router.get("/authorize")
def authorize(request: Request):
    _sweep()
    q = request.query_params
    client_id = q.get("client_id", "")
    redirect_uri = q.get("redirect_uri", "")
    state = q.get("state")
    code_challenge = q.get("code_challenge", "")
    scope = q.get("scope", _SCOPE)
    resource = q.get("resource")
    if any(isinstance(v, str) and "\x00" in v
           for v in (client_id, redirect_uri, state, code_challenge, scope, resource)):
        return _status_page("Invalid request", "Reconnect from your client to continue.", status=400)
    if len(code_challenge) > 256 or len(scope) > 200 or (resource is not None and len(resource) > 2048):
        return _status_page("Invalid request", "Reconnect from your client to continue.", status=400)
    if state is not None and ("\r" in state or "\n" in state or len(state) > 2048):
        return _status_page("Invalid state parameter", "Reconnect from your client to continue.", status=400)
    client = _clients.get(client_id)
    # A client_id MUST have been registered (DCR), and the redirect_uri MUST exactly
    # match one it registered. No fallback that skips the allow-list — that skip was the
    # open-redirect that let a self-registered client harvest a code to any attacker URL.
    if client is None:
        return _status_page(
            "Unknown client",
            "Register via dynamic client registration before authorizing.",
            status=400,
        )
    if not _valid_redirect_uri(redirect_uri) or redirect_uri not in client["redirect_uris"]:
        return _status_page("Invalid redirect_uri for this client", "Check the registered callback URL.", status=400)
    if q.get("code_challenge_method", "S256") != "S256" or not code_challenge:
        return _status_page("PKCE S256 required", "Reconnect using PKCE with code_challenge_method=S256.", status=400)
    if len(_pending) >= _MAX_PENDING:
        _evict_oldest(_pending)
    rid = secrets.token_urlsafe(16)
    p = {"client_id": client_id, "redirect_uri": redirect_uri, "state": state,
         "code_challenge": code_challenge, "scope": scope,
         "resource": resource, "ts": time.time()}
    _pending[rid] = p
    name = client.get("client_name") or client_id
    sc = session_user_claims(request.cookies.get(_SESSION_COOKIE))
    if sc:
        uid = sc["sub"]
        user = accounts.get_user(uid)
        sv = sc.get("sv")
        if user and user["is_active"] and (sv if sv is not None else 1) == user.get("session_version", 1):
            # Signed in already: zero clicks only for a client this user has consented to
            # before. A brand-new (e.g. attacker-registered) client always gets an explicit
            # consent screen naming the client + its redirect target — no silent grant.
            if oauth_state.approved(uid, client_id):
                _pending.pop(rid, None)
                return _issue_code(request, p, uid, set_session=False,
                                   session_version=user.get("session_version", 1))
            return _html(_consent_page(rid, name, redirect_uri, user["email"]))
    return _html(_page("login", rid, name))


@router.post("/oauth/consent")
def consent(request: Request, rid: str = Form("")):
    if not _same_origin_ok(request):
        return _status_page("Forbidden", "This request must come from this site's own pages.", status=403)
    p = _pending_ok(rid)
    if not p:
        return _status_page("Session expired", "Close this window and reconnect from your client.", status=400)
    sc = session_user_claims(request.cookies.get(_SESSION_COOKIE))
    user = accounts.get_user(sc["sub"]) if sc else None
    sv = sc.get("sv") if sc else None
    if not (user and user["is_active"] and (sv if sv is not None else 1) == user.get("session_version", 1)):
        name = (_clients.get(p["client_id"]) or {}).get("client_name") or "An MCP client"
        return _html(_page("login", rid, name), 401)
    p = _pending.pop(rid, None)
    if not p or (time.time() - p["ts"] > 600):
        return _status_page("Session expired", "Close this window and reconnect from your client.", status=400)
    oauth_state.approve(user["id"], p["client_id"])
    return _issue_code(request, p, user["id"], set_session=False,
                       session_version=user.get("session_version", 1))


def _pending_ok(rid: str) -> dict | None:
    if not rid:
        return None
    p = _pending.get(rid)
    return p if p and (time.time() - p["ts"] <= 600) else None


@router.post("/oauth/login")
def login(request: Request, rid: str = Form(""), email: str = Form(""), password: str = Form("")):
    if not _same_origin_ok(request):
        return _status_page("Forbidden", "This request must come from this site's own pages.", status=403)
    p = _pending_ok(rid)
    if not p:
        return _status_page("Session expired", "Close this window and reconnect from your client.", status=400)
    name = (_clients.get(p["client_id"]) or {}).get("client_name") or "An MCP client"
    if not email.strip() or not password:
        return _html(_page("login", rid, name, "Enter your email and password.", email_val=email), 400)
    try:
        user = accounts.authenticate(email, password)
    except EmailNotVerified as e:
        return _html(_page("login", rid, name, str(e), email_val=email), 403)
    if not user:
        return _html(_page("login", rid, name, "Incorrect email or password."), 401)
    p = _pending.pop(rid, None)
    if not p or (time.time() - p["ts"] > 600):
        return _status_page("Session expired", "Close this window and reconnect from your client.", status=400)
    # Entering credentials for this specific client IS the consent for it.
    oauth_state.approve(user["id"], p["client_id"])
    return _issue_code(request, p, user["id"], set_session=True,
                       session_version=user.get("session_version", 1))


@router.get("/signup")
def signup_page(request: Request):
    rid = request.query_params.get("rid", "")
    if not rid:
        return RedirectResponse("/login?mode=signup", status_code=302)
    p = _pending_ok(rid)
    if not p:
        return _status_page("Session expired", "Close this window and reconnect from your client.", status=400)
    name = (_clients.get(p["client_id"]) or {}).get("client_name") or "An MCP client"
    mode = "login" if request.query_params.get("login") else "signup"
    if mode == "signup" and not get_settings().open_signup:
        return _html(_page("login", rid, name, "Sign-ups are closed. Ask an admin for an account."), 403)
    return _html(_page(mode, rid, name))


@router.post("/oauth/signup")
def signup(request: Request, rid: str = Form(""), email: str = Form(""),
           password: str = Form(""), name: str = Form("")):
    if not _same_origin_ok(request):
        return _status_page("Forbidden", "This request must come from this site's own pages.", status=403)
    p = _pending_ok(rid)
    if not p:
        return _status_page("Session expired", "Close this window and reconnect from your client.", status=400)
    client_name = (_clients.get(p["client_id"]) or {}).get("client_name") or "An MCP client"
    if not get_settings().open_signup:
        return _html(_page("login", rid, client_name, "Sign-ups are closed."), 403)
    try:
        user = accounts.create_user(email, password, name=name or None)
        service.provision_workspace(user["id"])
    except MemError as e:
        return _html(_page("signup", rid, client_name, str(e), email_val=email), 400)
    p = _pending.pop(rid, None)
    if not p or (time.time() - p["ts"] > 600):
        return _status_page("Session expired", "Close this window and reconnect from your client.", status=400)
    if get_settings().require_email_verification and not user["email_verified"]:
        token = accounts.issue_token(user["id"], "verify_email", ttl_seconds=86400)
        verify_url = f"{_public_base_url(request)}/verify-email?token={token}"
        try:
            mailer.send_verification_email(user["email"], verify_url, name=user.get("name"))
        except (OSError, RuntimeError, smtplib.SMTPException, MemError):
            logger.warning("oauth verification email delivery failed for %s", user["id"], exc_info=True)
            return _html(_MESSAGE_PAGE.format(
                product=html.escape(names.DISPLAY_NAME),
                heading="Account created",
                body=(f"Your account for <!--email_off-->{html.escape(user['email'])}<!--/email_off--> "
                      "was created, but we could not send the verification email right now. "
                      "Request a new verification link below, then reconnect "
                      f"<b>{html.escape(client_name)}</b>."),
                alt='<a href="/resend-verification">Resend verification link</a>',
            ), 503)
        return _html(_MESSAGE_PAGE.format(
            product=html.escape(names.DISPLAY_NAME),
            heading="Verify your email",
            body=(f"We sent a confirmation link to <!--email_off-->{html.escape(user['email'])}"
                  "<!--/email_off-->. Click it to verify your account, then return to "
                  f"<b>{html.escape(client_name)}</b> and reconnect."),
            alt='<a href="/resend-verification">Resend verification link</a>',
        ))
    oauth_state.approve(user["id"], p["client_id"])
    return _issue_code(request, p, user["id"], set_session=True,
                       session_version=user.get("session_version", 1))


# ------------------------------------------------------------------------- token
@router.post("/token")
async def token(request: Request):
    form = await request.form()
    return await asyncio.to_thread(_token, form)


def _form_str(form, key: str, default: str = "") -> str | None:
    val = form.get(key)
    if val is None:
        return default
    if not isinstance(val, str) or "\x00" in val:
        return None
    return val


def _token(form):
    _sweep()
    grant = _form_str(form, "grant_type", "")
    client_id_arg = _form_str(form, "client_id", "")
    if grant is None or client_id_arg is None:
        return _no_store_cors(JSONResponse({"error": "invalid_request"}, status_code=400))
    if grant == "authorization_code":
        code = _form_str(form, "code", "")
        verifier = _form_str(form, "code_verifier", "")
        redir = _form_str(form, "redirect_uri", "")
        if code is None or verifier is None or redir is None:
            return _no_store_cors(JSONResponse({"error": "invalid_request"}, status_code=400))
        c = _codes.pop(code, None)
        if not c or c["exp"] < time.time():
            return _no_store_cors(JSONResponse({"error": "invalid_grant"}, status_code=400))
        if client_id_arg != c["client_id"]:
            return _no_store_cors(JSONResponse({"error": "invalid_grant"}, status_code=400))
        if c.get("redirect_uri") and redir != c["redirect_uri"]:
            return _no_store_cors(JSONResponse(
                {"error": "invalid_grant", "error_description": "redirect_uri mismatch"},
                status_code=400,
            ))
        # PKCE S256: BASE64URL(SHA256(verifier)) == code_challenge
        challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
        if not verifier or not hmac.compare_digest(challenge, c["code_challenge"] or ""):
            return _no_store_cors(JSONResponse(
                {"error": "invalid_grant", "error_description": "PKCE failed"}, status_code=400))
        client_id = c["client_id"] or "public"
        sub = c.get("sub") or ""
        user = accounts.get_user(sub) if sub else None
        c_sv = c.get("sv")
        if (
            not user
            or not user["is_active"]
            or (c_sv if c_sv is not None else 1) != user.get("session_version", 1)
            or not oauth_state.approved(user["id"], client_id)
        ):
            return _no_store_cors(JSONResponse({"error": "invalid_grant"}, status_code=400))
        sv = user.get("session_version", 1)
        access, ttl = mint_access_token(client_id, user["id"], c.get("scope", _SCOPE), session_version=sv)
        rt = _mint_refresh(client_id, user["id"], c.get("scope", _SCOPE), session_version=sv)
        return _no_store_cors(JSONResponse({
            "access_token": access, "token_type": "Bearer", "expires_in": ttl,
            "refresh_token": rt, "scope": c.get("scope", _SCOPE),
        }))
    if grant == "refresh_token":
        rt = _form_str(form, "refresh_token", "")
        if rt is None:
            return _no_store_cors(JSONResponse({"error": "invalid_request"}, status_code=400))
        r = _refresh.get(rt)
        user = accounts.get_user(r["sub"]) if r else None
        r_sv = r.get("sv") if r else None
        if (
            not user
            or not user["is_active"]
            or (r_sv if r_sv is not None else 1) != user.get("session_version", 1)
            or not oauth_state.approved(user["id"], r["client_id"])
        ):
            return _no_store_cors(JSONResponse({"error": "invalid_grant"}, status_code=400))
        rotated = oauth_state.rotate_refresh(rt, client_id_arg)
        if not rotated:
            return _no_store_cors(JSONResponse({"error": "invalid_grant"}, status_code=400))
        new_rt, r = rotated
        sv = user.get("session_version", 1)
        access, ttl = mint_access_token(r["client_id"], user["id"], r.get("scope", _SCOPE), session_version=sv)
        return _no_store_cors(JSONResponse({
            "access_token": access, "token_type": "Bearer", "expires_in": ttl,
            "refresh_token": new_rt, "scope": r.get("scope", _SCOPE),
        }))
    return _no_store_cors(JSONResponse({"error": "unsupported_grant_type"}, status_code=400))


def _mint_refresh(client_id: str, sub: str, scope: str, *, session_version: int = 1) -> str:
    rt = secrets.token_urlsafe(32)
    _refresh[rt] = {"client_id": client_id, "sub": sub, "scope": scope,
                    "sv": session_version, "exp": time.time() + _REFRESH_TTL}
    return rt


def www_authenticate() -> str:
    return f'Bearer resource_metadata="{_issuer()}{_WELL_KNOWN_PRM}"'
