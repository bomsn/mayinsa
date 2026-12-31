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

import html
import secrets
import time
import uuid
from urllib.parse import quote

import jwt
from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse, Response
from starlette.background import BackgroundTask

from .. import extensions
from ..config import get_settings
from ..core import account_mail, accounts, agent_keys, oauth_state, service, workspaces
from ..core.errors import EmailNotVerified, InvalidInput, MemError, NotFound
from ..identity import Caller, same_secret
from . import (
    entrance,
    oauth_discovery,
    oauth_pages,
    oauth_question,
    oauth_register,
    oauth_tokens,
    sessions,
)
from .oauth_discovery import SCOPE as _SCOPE
from .oauth_discovery import resource as _resource
from .oauth_discovery import www_authenticate  # noqa: F401 - part of this module's interface
from .oauth_register import clients as _clients
from .oauth_register import valid_redirect_uri
from .oauth_tokens import mint_access_token  # noqa: F401 - part of this module's interface
from .oauth_tokens import mint_renewal as _mint_refresh  # noqa: F401 - part of this module's interface
from .oauth_tokens import renewals as _refresh  # noqa: F401 - part of this module's interface
from .sessions import JWT_LEEWAY as _JWT_LEEWAY
from .sessions import SESSION_COOKIE as _SESSION_COOKIE  # noqa: F401 - part of this module's interface
from .sessions import issuer as _issuer
from .sessions import jwt_key as _jwt_key
from .sessions import mint_session, session_user_id  # noqa: F401 - part of this module's interface

router = APIRouter()
router.include_router(oauth_discovery.router)
router.include_router(oauth_register.router)
router.include_router(oauth_tokens.router)

_codes = oauth_state.Store("code", ttl=300)

_MAX_CODES = 5000
_CODE_TTL = 300


def _evict_oldest(store) -> int:
    return store.evict_oldest()


# --------------------------------------------------------------------------- JWT
def verify_jwt(token: str, *, run_out_too: bool = False) -> dict | None:
    try:
        return jwt.decode(token, _jwt_key(), algorithms=["HS256"], audience=_resource(),
                          issuer=_issuer(), leeway=_JWT_LEEWAY,
                          options={"verify_exp": not run_out_too})
    except (jwt.PyJWTError, ValueError):
        return None


def connection_of(token: str) -> str | None:
    """The account and app a sign-in was issued to, whether or not it still counts; None for
    anything we never signed. Asks no database."""
    if not get_settings().oauth_active:
        return None
    claims = verify_jwt(token, run_out_too=True)
    return f"{claims.get('sub')}:{claims.get('client_id')}" if claims else None


def bearer_caller(token: str) -> Caller | None:
    """The caller behind `token` (the static shared secret, a hosted per-agent key, OR a
    valid issued JWT), or None when it is none of those. The credential's subject, user
    tenant id, session version, client approval, agent handle, defaults, and client are
    checked so writes stay scoped and attributed accurately."""
    s = get_settings()
    if s.api_token and same_secret(token, s.api_token):
        try:
            operator = None if s.uses_sqlite else accounts.operator_id()
        except NotFound:
            return None
        return _acting(operator, actor="token") if operator else Caller(actor="token")
    if not s.uses_sqlite and agent_keys.is_agent_key(token):
        return agent_keys.authenticate(token)
    if not s.oauth_active:  # no OAuth served (disabled, or a SQLite store): no tokens issued
        return None
    claims = verify_jwt(token)
    return _signed_in_caller(claims) if claims is not None else None


def _signed_in_caller(claims: dict) -> Caller | None:
    """The caller behind an issued token's claims, while the account is active, has not
    signed out everywhere since, and still has the app connected."""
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
    # and revocation acts on the id).
    cid = claims.get("client_id")
    if not cid:
        return _acting(sub, actor=f"user:{sub}")
    workspace_id = oauth_state.approved(sub, cid)
    if workspace_id is None:
        return None
    name = claims.get("client_name")
    return Caller(actor=f"user:{sub}", user_id=sub, workspace_id=workspace_id,
                  client=f"{name} ({cid})" if name else cid, held=claims.get("held"),
                  connection=cid, scope=claims.get("scope"))


def _acting(user_id: str, *, actor: str) -> Caller | None:
    """The account in its own workspace, or None when there is no such account."""
    try:
        return workspaces.caller(user_id, actor=actor)
    except (NotFound, ValueError):
        return None


# ------------------------------------------------------------ authorize + login/signup


def _issue_code(p: dict, user: dict, secret: str | None) -> Response:
    """Create an auth code bound to the user and send it to the client."""
    if len(_codes) >= _MAX_CODES:
        _evict_oldest(_codes)
    code = secrets.token_urlsafe(32)
    held = entrance.now().app_secret.lock(secret, code, p["client_id"])
    _codes[code] = {**p, "sub": user["id"], "sv": user["session_version"], "held": held,
                    "exp": time.time() + _CODE_TTL}
    sep = "&" if "?" in p["redirect_uri"] else "?"
    url = f"{p['redirect_uri']}{sep}code={code}"
    if p.get("state"):
        url += f"&state={quote(str(p['state']), safe='')}"
    return RedirectResponse(url, status_code=302)


@router.get("/authorize")
def authorize(request: Request):
    oauth_state.sweep()
    q = request.query_params
    client_id = q.get("client_id", "")
    redirect_uri = q.get("redirect_uri", "")
    state = q.get("state")
    code_challenge = q.get("code_challenge", "")
    scope = q.get("scope", _SCOPE)
    resource = q.get("resource")
    if any(isinstance(v, str) and "\x00" in v
           for v in (client_id, redirect_uri, state, code_challenge, scope, resource)):
        return oauth_pages.refused("Invalid request.")
    if len(code_challenge) > 256 or len(scope) > 200 or (resource is not None and len(resource) > 2048):
        return oauth_pages.refused("Invalid request.")
    if state is not None and ("\r" in state or "\n" in state or len(state) > 2048):
        return oauth_pages.refused("Invalid state parameter.")
    client = _clients.get(client_id)
    # A client_id MUST have been registered (DCR), and the redirect_uri MUST exactly
    # match one it registered. No fallback skips the allow-list: it would let anybody who
    # registers a client send a code to an address of their own.
    if client is None:
        return oauth_pages.refused("Unknown client. Register it first (dynamic client registration).")
    if not valid_redirect_uri(redirect_uri) or redirect_uri not in client["redirect_uris"]:
        return oauth_pages.refused("Invalid redirect_uri for this client.")
    if extensions.connection(scope) is not extensions.connection(client.get("scope")):
        return oauth_pages.refused("This client registered for another scope.")
    if q.get("code_challenge_method", "S256") != "S256" or not code_challenge:
        return oauth_pages.refused("PKCE with code_challenge_method=S256 is required.")
    rid, p = oauth_question.ask(
        request, client_id=client_id, redirect_uri=redirect_uri, state=state,
        code_challenge=code_challenge, scope=scope, resource=resource)
    page = _next_page(request, rid, p)
    oauth_question.stay(page, p)
    return page


def _next_page(request: Request, rid: str, p: dict) -> Response:
    """What stands between this person and the connection: signing in, saying yes, or
    nothing."""
    user = sessions.signed_in(request)
    if user is None:
        return _sign_in_first(request, rid, p)
    if entrance.now().connects_silently and oauth_state.approved(user["id"], p["client_id"]):
        # Signed in already: zero clicks only for a client this user has consented to
        # before. A brand-new (e.g. attacker-registered) client always gets an explicit
        # consent screen naming the client + its redirect target: no silent grant.
        oauth_question.answer(rid)
        return _connect(request, p, user)
    kind = extensions.connection(p["scope"])
    return oauth_pages.respond(oauth_pages.consent(
        rid, _app_name(p), p["redirect_uri"], user["email"], wants=kind and kind.wants))


def _sign_in_first(request: Request, rid: str, p: dict, status: int = 200) -> Response:
    elsewhere = entrance.now().ask(request, f"/oauth/continue?rid={rid}")
    return elsewhere or _sign_in_page("login", rid, p, status=status)


@router.get("/oauth/continue")
def go_on(request: Request, rid: str = ""):
    """Back from a sign-in that has its own pages."""
    p = oauth_question.still_open(request, rid)
    if not p:
        return oauth_pages.notice(*_EXPIRED, status=400)
    return _next_page(request, rid, p)


_FORBIDDEN = ("Forbidden", "This request must come from this site's own pages.")
_EXPIRED = ("This took too long", "Close this window and connect again from your app.")


@router.post("/oauth/consent")
def consent(request: Request, rid: str = Form("")):
    if not sessions.same_origin(request):
        return oauth_pages.notice(*_FORBIDDEN, status=403)
    p = oauth_question.still_open(request, rid)
    if not p:
        return oauth_pages.notice(*_EXPIRED, status=400)
    user = sessions.signed_in(request)
    if user is None:
        return _sign_in_first(request, rid, p, status=401)
    if not oauth_question.answer(rid):
        return oauth_pages.notice(*_EXPIRED, status=400)
    return _connect(request, p, user)


def _connect(request: Request, p: dict, user: dict) -> Response:
    """Give the app its place among the connected ones and send it its code, or say why
    not. Every way of connecting ends here, a returning app's included."""
    secret = entrance.now().app_secret.new()
    was_connected = oauth_state.approved(user["id"], p["client_id"])
    try:
        oauth_state.approve(user["id"], p["client_id"])
        then = entrance.now().app_connected(request, user, p["client_id"], secret)
    except InvalidInput as e:
        return oauth_pages.too_many_apps(e)
    except MemError as e:  # the browser was signed out in this very moment, or its key is gone
        if not was_connected:
            oauth_state.revoke_connection(user["id"], p["client_id"])
        return oauth_pages.notice("Not connected", f"{e} Then connect again from your app.",
                                  status=409, alt='<a href="/login">Sign in</a>')
    except Exception:  # allow-broad: an app that got nothing is not a connected one
        if not was_connected:
            oauth_state.revoke_connection(user["id"], p["client_id"])
        raise
    response = _issue_code(p, user, secret)
    if then:
        response.background = BackgroundTask(then)
    return response


def _sign_in_and_connect(request: Request, p: dict, user: dict) -> Response:
    response = _connect(request, p, user)
    if response.status_code == 302:
        sessions.sign_in(response, user)  # the next app connects without typing it again
    return response


def _app_name(p: dict) -> str:
    return (_clients.get(p["client_id"]) or {}).get("client_name") or "An MCP client"


def _sign_in_page(mode: str, rid: str, p: dict, error: str = "", email: str = "",
                  status: int = 200) -> Response:
    return oauth_pages.respond(oauth_pages.sign_in(
        mode, rid, _app_name(p), p["redirect_uri"], error, email_val=email), status)


@router.post("/oauth/login")
def login(request: Request, rid: str = Form(""), email: str = Form(""), password: str = Form("")):
    if not sessions.same_origin(request):
        return oauth_pages.notice(*_FORBIDDEN, status=403)
    p = oauth_question.still_open(request, rid)
    if not p:
        return oauth_pages.notice(*_EXPIRED, status=400)
    if not email.strip() or not password:
        return _sign_in_page("login", rid, p, "Enter your email and password.", email, 400)
    try:
        user = accounts.authenticate(email, password, known_user_id=sessions.known_user_id(request))
    except EmailNotVerified as e:
        return _sign_in_page("login", rid, p, str(e), email, 403)
    if not user:
        return _sign_in_page("login", rid, p, sessions.wrong_password(), status=401)
    if not oauth_question.answer(rid):
        return oauth_pages.notice(*_EXPIRED, status=400)
    # Entering credentials on a page that names the app and where it sends them IS the consent.
    return _sign_in_and_connect(request, p, user)


@router.get("/signup")
def signup_page(request: Request):
    rid = request.query_params.get("rid", "")
    if not rid:
        return RedirectResponse("/login?mode=signup", status_code=302)
    p = oauth_question.still_open(request, rid)
    if not p:
        return oauth_pages.notice(*_EXPIRED, status=400)
    mode = "login" if request.query_params.get("login") else "signup"
    if mode == "signup" and not get_settings().open_signup:
        return _sign_in_page("login", rid, p, "Sign-ups are closed. Ask an admin for an account.",
                             status=403)
    return _sign_in_page(mode, rid, p)


@router.post("/oauth/signup")
def signup(request: Request, rid: str = Form(""), email: str = Form(""),
           password: str = Form(""), name: str = Form("")):
    if not sessions.same_origin(request):
        return oauth_pages.notice(*_FORBIDDEN, status=403)
    p = oauth_question.still_open(request, rid)
    if not p:
        return oauth_pages.notice(*_EXPIRED, status=400)
    if not get_settings().open_signup:
        return _sign_in_page("login", rid, p, "Sign-ups are closed.", status=403)
    try:
        user = accounts.create_user(email, password, name=name or None)
        service.provision_workspace(user["id"])
    except MemError as e:
        return _sign_in_page("signup", rid, p, str(e), email, 400)
    if not oauth_question.answer(rid):
        return oauth_pages.notice(*_EXPIRED, status=400)
    if get_settings().require_email_verification and not user["email_verified"]:
        client_name = _app_name(p)
        if not account_mail.send_confirmation(user, sessions.public_base_url(request)):
            return oauth_pages.message(
                heading="Account created",
                body=(f"Your account for <!--email_off-->{html.escape(user['email'])}<!--/email_off--> "
                      "was created, but we could not send the verification email right now. "
                      "Request a new verification link below, then reconnect "
                      f"<b>{html.escape(client_name)}</b>."),
                alt='<a href="/resend-verification">Resend verification link</a>',
                status=503)
        return oauth_pages.message(
            heading="Verify your email",
            body=(f"We sent a confirmation link to <!--email_off-->{html.escape(user['email'])}"
                  "<!--/email_off-->. Click it to verify your account, then return to "
                  f"<b>{html.escape(client_name)}</b> and reconnect."),
            alt='<a href="/resend-verification">Resend verification link</a>')
    return _sign_in_and_connect(request, p, user)
