"""Same-origin browser interface. Cookies never authorize the public MCP/API routes."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import logging
import re
import secrets
import smtplib
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID
from typing import Literal

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from .. import identity, names
from ..config import get_settings
from ..core import accounts, mailer, render, service, transfer
from ..core.errors import EmailNotVerified, MemError
from ..ratelimit import allow_ip
from . import oauth

logger = logging.getLogger(names.APP)
router = APIRouter()
ASSETS = Path(__file__).with_name("web")
# Named for the product, as the session cookie is (oauth._SESSION_COOKIE).
_LOGIN_CSRF_COOKIE = f"{names.APP}_login_csrf"
_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; "
                               "img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'; "
                               "form-action 'self'; object-src 'none'",
    "X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin", "Cache-Control": "no-store",
}


_BROWSER_PATHS = frozenset({
    "/", "/login", "/app", "/verify-email", "/resend-verification",
    "/forgot-password", "/reset-password",
})


_RATE_LIMIT_STYLE = (
    ":root{color-scheme:dark}body{font:15px/1.5 -apple-system,BlinkMacSystemFont,"
    "'Segoe UI',Roboto,sans-serif;background:#0c0c0e;color:#ededf0;margin:0;min-height:100vh;"
    "display:flex;align-items:center;justify-content:center;padding:24px;box-sizing:border-box}"
    ".card{width:100%;max-width:400px;background:#16161a;border:1px solid #27272e;"
    "border-radius:12px;padding:28px}h1{font-size:1.2rem;margin:0 0 8px}"
    "p{color:#9a9aa6;margin:0 0 18px}a{color:#ededf0;text-decoration:underline}"
)
_RATE_LIMIT_STYLE_HASH = (
    "'sha256-"
    + base64.b64encode(hashlib.sha256(_RATE_LIMIT_STYLE.encode("utf-8")).digest()).decode("ascii")
    + "'"
)
_RATE_LIMIT_HEADERS = {
    **_HEADERS,
    "Content-Security-Policy": (
        f"default-src 'self'; script-src 'self'; style-src 'self' {_RATE_LIMIT_STYLE_HASH}; "
        "img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'; "
        "form-action 'self'; object-src 'none'"
    ),
}
_RATE_LIMIT_HTML = (
    "<!doctype html><html><head><meta charset=utf-8>"
    "<meta name=viewport content='width=device-width,initial-scale=1'>"
    "<meta name=color-scheme content=dark><title>Too many requests</title>"
    f"<style>{_RATE_LIMIT_STYLE}</style></head><body><main class=card><h1>Too many attempts</h1>"
    "<p>Please wait a minute before trying again.</p>"
    "<a href='/login'>Back to sign in</a></main></body></html>"
)


class BrowserHeadersMiddleware:
    """Keep private browser responses out of caches without buffering MCP streams."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        browser_path = path in _BROWSER_PATHS or path.startswith("/app/")
        if scope["type"] != "http" or not browser_path:
            return await self.app(scope, receive, send)
        # /login, /verify-email, /resend-verification, /forgot-password, /reset-password
        # are already throttled in BearerAuthMiddleware; only throttle workspace routes here.
        if path == "/" or path == "/app" or path.startswith("/app/"):
            # Rely on ASGI scope['client'] (populated from trusted --forwarded-allow-ips hops),
            # never raw X-Real-IP/X-Forwarded-For headers that a caller could spoof to bypass limits.
            ip = (scope.get("client") or ("unknown", 0))[0]
            if not await asyncio.to_thread(allow_ip, ip):
                if path.startswith("/app/api/"):
                    return await JSONResponse(
                        {"detail": "rate limit exceeded"}, status_code=429,
                        headers={**_HEADERS, "Retry-After": "60"},
                    )(scope, receive, send)
                return await HTMLResponse(
                    _RATE_LIMIT_HTML, status_code=429,
                    headers={**_RATE_LIMIT_HEADERS, "Retry-After": "60"},
                )(scope, receive, send)

        async def private_send(message):
            if message["type"] == "http.response.start":
                overrides = {k.lower().encode(): v.encode() for k, v in _HEADERS.items()}
                message["headers"] = [(k, v) for k, v in message.get("headers", [])
                                      if k.lower() not in overrides] + list(overrides.items())
            await send(message)
        await self.app(scope, receive, private_send)


_ASSET_HASH_CACHE: dict[str, tuple[int, int, str]] = {}
_TOKEN_RE = re.compile(r"\{\{(\w+)\}\}")


def _asset_version(asset: str) -> str:
    path = ASSETS / asset
    st = path.stat()
    cached = _ASSET_HASH_CACHE.get(asset)
    if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2]
    ver = hashlib.sha256(path.read_bytes()).hexdigest()[:12]
    _ASSET_HASH_CACHE[asset] = (st.st_mtime_ns, st.st_size, ver)
    return ver


def _brand_url() -> str:
    d = (get_settings().domain or "").strip().lower().rstrip("/")
    host = (urlsplit(f"//{d}").hostname or "") if d else ""
    if host == "mayinsa.com" or host.endswith(".mayinsa.com"):
        return "https://mayinsa.com"
    return "/"


def _page(name: str, **values) -> HTMLResponse:
    body = (ASSETS / name).read_text(encoding="utf-8")
    # A deployment must not reuse a cached script, stylesheet, or icon sprite from an older UI.
    for asset in ("app.js", "style.css", "mark.svg"):
        body = body.replace(f'/assets/{asset}"', f'/assets/{asset}?v={_asset_version(asset)}"')
    icons_version = _asset_version("icons.svg")
    body = body.replace("/assets/icons.svg#", f"/assets/icons.svg?v={icons_version}#")
    # the product's name comes from names.py, never the page's text
    values = {
        "product": names.DISPLAY_NAME, "app": names.APP,
        "initial": names.DISPLAY_NAME[:1],
        "brand_url": _brand_url(),
        "notice": "", "resend_hidden": "hidden", "forgot_hidden": "",
        "forgot_aux_hidden": "hidden", "email_val": "", "pw_attrs": "",
        "pw_hint": "", "pw_hint_hidden": "hidden", "pw_autofocus": "",
        "email_autofocus": "", "subtitle_email": "", "subtitle_email_hidden": "hidden",
        "subtitle_after": "", "form_action": "/login", "page_title": "Sign in",
        **values,
    }
    if values.get("switch_text") == "":
        body = body.replace('  <p class="login-switch"><a href="{{switch_url}}">{{switch_text}}</a></p>\n', "")
    body = _TOKEN_RE.sub(
        lambda m: html.escape(str(values[m.group(1)]), quote=True) if m.group(1) in values else m.group(0),
        body,
    )
    return HTMLResponse(body, headers=_HEADERS)


def _user(request: Request):
    sc = oauth.session_user_claims(request.cookies.get(oauth._SESSION_COOKIE))
    uid = sc.get("sub") if sc else None
    try:
        uid = str(UUID(uid)) if uid else None
    except (ValueError, TypeError):
        uid = None
    user = accounts.get_user(uid) if uid else None
    if not (user and user["is_active"]):
        return None
    sv = sc.get("sv") if sc else None
    if (sv if sv is not None else 1) != user.get("session_version", 1):
        return None
    return user


def _csrf(request: Request) -> str:
    return hmac.new(oauth._jwt_key(), request.cookies.get(oauth._SESSION_COOKIE, "").encode(),
                    hashlib.sha256).hexdigest()


_NOT_OURS = "This request must come from this site's own pages."


def _origins(request: Request) -> set[str]:
    """Where this site's own pages are served from. On a public HTTPS deployment,
    only ``oauth._issuer()`` (``https://<DOMAIN>``) is trusted -- never the plain
    ``http://<DOMAIN>`` that nginx forwards on loopback with ``Host: $host``.
    Local/dev runs (non-https issuer) also allow the request's own URL."""
    issuer = oauth._issuer()
    if issuer.startswith("https://"):
        return {issuer}
    return {issuer, str(request.base_url).rstrip("/")}


def _same_origin(request: Request):
    origin = request.headers.get("origin")
    if origin and origin not in _origins(request):
        raise HTTPException(403, _NOT_OURS)
    if request.headers.get("sec-fetch-site") == "cross-site":
        raise HTTPException(403, _NOT_OURS)


async def require_user(request: Request):
    user = await asyncio.to_thread(_user, request)
    if not user:
        raise HTTPException(401, "Your session ended. Sign in again to continue.")
    if request.method not in ("GET", "HEAD"):
        _same_origin(request)
        if not hmac.compare_digest(request.headers.get("x-csrf-token", ""), _csrf(request)):
            raise HTTPException(403, "Please reload the page before saving.")
    request.scope["mayinsa_user_id"] = user["id"]
    with identity.acting_as(identity.Caller(actor=user["email"], user_id=user["id"], client=CLIENT)):
        yield user


def _set_login_csrf(response: Response, nonce: str) -> None:
    response.set_cookie(
        _LOGIN_CSRF_COOKIE, nonce, max_age=3600, httponly=True,
        secure=oauth._issuer().startswith("https"), samesite="lax", path="/",
    )


def _clear_login_csrf(response: Response) -> None:
    response.delete_cookie(
        _LOGIN_CSRF_COOKIE, path="/",
        secure=oauth._issuer().startswith("https"), httponly=True, samesite="lax",
    )


def _check_login_csrf(request: Request, csrf: str) -> bool:
    expected = request.cookies.get(_LOGIN_CSRF_COOKIE, "")
    return bool(expected and csrf and hmac.compare_digest(expected, csrf))


def _login_csrf_nonce(request: Request | None) -> str:
    if request is not None:
        existing = request.cookies.get(_LOGIN_CSRF_COOKIE, "")
        if len(existing) >= 20:
            return existing
    return secrets.token_urlsafe(32)


def _auth_flow_page(
    *,
    page_title: str,
    eyebrow: str,
    heading: str,
    subtitle: str,
    subtitle_email: str = "",
    subtitle_after: str = "",
    form_action: str = "/login",
    button: str = "Continue",
    token_val: str = "",
    notice: str = "",
    error: str = "",
    show_email: bool = False,
    email_val: str = "",
    show_password: bool = False,
    pw_label: str = "Password",
    pw_auto: str = "new-password",
    show_form: bool = True,
    show_resend: bool = False,
    show_forgot: bool = False,
    status: int = 200,
    request: Request | None = None,
) -> HTMLResponse:
    nonce = _login_csrf_nonce(request)
    response = _page(
        "auth_flow.html",
        page_title=page_title,
        eyebrow=eyebrow,
        heading=heading,
        subtitle=subtitle,
        subtitle_email=subtitle_email,
        subtitle_email_hidden="" if subtitle_email else "hidden",
        subtitle_after=subtitle_after,
        notice=notice,
        error=error,
        nonce=nonce,
        form_action=form_action,
        form_hidden="" if show_form else "hidden",
        token_val=token_val,
        email_hidden="" if show_email else "hidden",
        email_val=email_val,
        email_autofocus="autofocus" if show_email else "",
        email_required="required" if show_email else "",
        email_disabled="" if show_email else "disabled",
        pw_hidden="" if show_password else "hidden",
        pw_autofocus="autofocus" if (show_password and not show_email) else "",
        pw_attrs="minlength=8 maxlength=72" if (show_password and pw_auto == "new-password") else "",
        pw_required="required" if show_password else "",
        pw_disabled="" if show_password else "disabled",
        pw_label=pw_label,
        pw_auto=pw_auto,
        button=button,
        resend_hidden="" if show_resend else "hidden",
        forgot_aux_hidden="" if show_forgot else "hidden",
    )
    response.status_code = status
    _set_login_csrf(response, nonce)
    return response


def _login_page(request: Request, error="", mode="login", status=200, notice="",
                show_resend: bool = False, email_val: str = ""):
    nonce = _login_csrf_nonce(request)
    signup = mode == "signup" and get_settings().open_signup
    switch_text = ("Already have an account? Sign in" if signup else
                   ("New here? Create an account" if get_settings().open_signup else ""))
    response = _page("login.html", nonce=nonce, error=error, notice=notice,
                     page_title="Create account" if signup else "Sign in",
                     heading="Create your account" if signup else "Welcome back.",
                     subtitle="A home for everything worth remembering.",
                     button="Create account" if signup else "Sign in",
                     pw_auto="new-password" if signup else "current-password",
                     pw_attrs="minlength=8 maxlength=72" if signup else "",
                     pw_hint="At least 8 characters" if signup else "",
                     pw_hint_hidden="" if signup else "hidden",
                     form_action="/login?mode=signup" if signup else "/login",
                     email_val=email_val,
                     mode="signup" if signup else "login",
                     switch_url="/login" if signup else "/login?mode=signup",
                     switch_text=switch_text,
                     forgot_hidden="hidden" if signup else "",
                     resend_hidden="" if show_resend else "hidden")
    response.status_code = status
    _set_login_csrf(response, nonce)
    return response


@router.get("/")
@router.get("/app")
def home(request: Request):
    if not _user(request):
        return RedirectResponse("/login", 303)
    return _page("dashboard.html")


_LOGIN_NOTICES = {
    "password_reset": "Your password has been updated. Sign in with your new password.",
    "deleted": "Your account and workspace data have been permanently deleted.",
}


@router.get("/login")
def login_page(request: Request):
    if _user(request):
        return RedirectResponse("/app", 303)
    notice = _LOGIN_NOTICES.get(request.query_params.get("notice", ""), "")
    return _login_page(request, mode=request.query_params.get("mode", "login"), notice=notice)


@router.post("/login")
def login(request: Request, email: str = Form(""), password: str = Form(""),
          csrf: str = Form(""), mode: str = Form("login")):
    _same_origin(request)
    if not _check_login_csrf(request, csrf):
        return _login_page(request, "The sign-in page expired. Please try again.", mode, 403, email_val=email)
    if not email.strip() or not password:
        return _login_page(request, "Enter your email and password.", mode, 400, email_val=email)
    try:
        if mode == "signup":
            if not get_settings().open_signup:
                return _login_page(request, "Account creation is closed.", "login", 403, email_val=email)
            user = accounts.create_user(email, password)
            service.provision_workspace(user["id"])
            if get_settings().require_email_verification and not user["email_verified"]:
                token = accounts.issue_token(user["id"], "verify_email", ttl_seconds=86400)
                verify_url = f"{_public_base_url(request)}/verify-email?token={token}"
                try:
                    mailer.send_verification_email(user["email"], verify_url, name=user.get("name"))
                except (OSError, RuntimeError, smtplib.SMTPException, MemError):
                    logger.warning("verification email delivery failed for %s", user["id"], exc_info=True)
                    return _auth_flow_page(
                        page_title="Verify email",
                        eyebrow="Check your email",
                        heading="Account created.",
                        subtitle="Account created for",
                        subtitle_email=user["email"],
                        subtitle_after=", but we could not reach the mail server.",
                        error="We could not send your verification link right now. Use resend below to try again.",
                        show_form=False,
                        show_resend=True,
                        status=503,
                        request=request,
                    )
                return _auth_flow_page(
                    page_title="Check your email",
                    eyebrow="Email verification",
                    heading="Check your email.",
                    subtitle="We sent a confirmation link to",
                    subtitle_email=user["email"],
                    subtitle_after=".",
                    notice="Open the link in your inbox to verify your email and open your workspace.",
                    show_form=False,
                    show_resend=True,
                    request=request,
                )
        else:
            user = accounts.authenticate(email, password)
    except EmailNotVerified as e:
        return _login_page(request, str(e), mode, 403, show_resend=True, email_val=email)
    except MemError as e:
        return _login_page(request, str(e), mode, 400, email_val=email)
    if not user:
        return _login_page(request, "Incorrect email or password.", mode, 401)
    secure = oauth._issuer().startswith("https")
    response = RedirectResponse("/app", 303, headers={"Cache-Control": "no-store"})
    response.set_cookie(oauth._SESSION_COOKIE,
                        oauth.mint_session(user["id"], user.get("session_version", 1)),
                        max_age=get_settings().session_ttl, httponly=True,
                        secure=secure, samesite="lax", path="/")
    _clear_login_csrf(response)
    return response


@router.get("/verify-email")
def verify_email_page(request: Request):
    token = request.query_params.get("token", "").strip()
    if not accounts.peek_token(token, "verify_email"):
        return _auth_flow_page(
            page_title="Verify email",
            eyebrow="Email verification",
            heading="Link expired.",
            subtitle="That verification link is invalid or has already been used.",
            error="Request a fresh verification link below.",
            show_form=False,
            show_resend=True,
            status=400,
        )
    return _auth_flow_page(
        page_title="Verify email",
        eyebrow="Confirm your address",
        heading="Verify your email.",
        subtitle="Confirm below to activate your account and sign in.",
        form_action="/verify-email",
        button="Verify & open workspace",
        token_val=token,
        request=request,
    )


@router.post("/verify-email")
def verify_email_submit(request: Request, token: str = Form(""), csrf: str = Form("")):
    _same_origin(request)
    if not _check_login_csrf(request, csrf):
        return _auth_flow_page(
            page_title="Verify email",
            eyebrow="Email verification",
            heading="Verification expired.",
            subtitle="Your confirmation form expired. Open your email link again.",
            error="Please retry from your verification email.",
            show_form=False,
            show_resend=True,
            status=403,
            request=request,
        )
    user = accounts.verify_email_token(token.strip())
    if not user:
        return _auth_flow_page(
            page_title="Verify email",
            eyebrow="Email verification",
            heading="Link expired.",
            subtitle="That verification link is invalid or has already been used.",
            error="Request a fresh verification link below.",
            show_form=False,
            show_resend=True,
            status=400,
            request=request,
        )
    secure = oauth._issuer().startswith("https")
    response = RedirectResponse("/app", 303, headers={"Cache-Control": "no-store"})
    response.set_cookie(oauth._SESSION_COOKIE,
                        oauth.mint_session(user["id"], user.get("session_version", 1)),
                        max_age=get_settings().session_ttl, httponly=True,
                        secure=secure, samesite="lax", path="/")
    _clear_login_csrf(response)
    return response


@router.get("/resend-verification")
def resend_verification_page(request: Request):
    return _auth_flow_page(
        page_title="Resend verification",
        eyebrow="Email verification",
        heading="Resend verification link.",
        subtitle="Enter your email address and we will send a fresh link if your account is still unverified.",
        form_action="/resend-verification",
        button="Send verification link",
        show_email=True,
        request=request,
    )


@router.post("/resend-verification")
def resend_verification_submit(request: Request, email: str = Form(""), csrf: str = Form("")):
    _same_origin(request)
    if not _check_login_csrf(request, csrf):
        return _auth_flow_page(
            page_title="Resend verification",
            eyebrow="Email verification",
            heading="Resend verification link.",
            subtitle="Enter your email address and we will send a fresh link if your account is still unverified.",
            form_action="/resend-verification",
            button="Send verification link",
            show_email=True,
            email_val=email,
            error="The form expired. Please submit again.",
            status=403,
            request=request,
        )
    if not email.strip():
        return _auth_flow_page(
            page_title="Resend verification",
            eyebrow="Email verification",
            heading="Resend verification link.",
            subtitle="Enter your email address and we will send a fresh link if your account is still unverified.",
            form_action="/resend-verification",
            button="Send verification link",
            show_email=True,
            error="Enter your email address.",
            status=400,
            request=request,
        )
    u = accounts.get_user_by_email(email)
    if u and u["is_active"] and not u["email_verified"]:
        token = accounts.issue_token(u["id"], "verify_email", ttl_seconds=86400)
        verify_url = f"{_public_base_url(request)}/verify-email?token={token}"
        try:
            mailer.send_verification_email(u["email"], verify_url, name=u.get("name"))
        except (OSError, RuntimeError, smtplib.SMTPException, MemError):
            logger.warning("resend verification delivery failed for %s", u["id"], exc_info=True)
    return _auth_flow_page(
        page_title="Check your email",
        eyebrow="Email verification",
        heading="Check your email.",
        subtitle="If an unverified account exists for that address, we sent a verification link.",
        notice="Links stay active for 24 hours.",
        show_form=False,
        request=request,
    )


@router.get("/forgot-password")
def forgot_password_page(request: Request):
    return _auth_flow_page(
        page_title="Forgot password",
        eyebrow="Account recovery",
        heading="Reset your password.",
        subtitle="Enter your account email and we will send a password reset link.",
        form_action="/forgot-password",
        button="Send reset link",
        show_email=True,
        request=request,
    )


@router.post("/forgot-password")
def forgot_password_submit(request: Request, email: str = Form(""), csrf: str = Form("")):
    _same_origin(request)
    if not _check_login_csrf(request, csrf):
        return _auth_flow_page(
            page_title="Forgot password",
            eyebrow="Account recovery",
            heading="Reset your password.",
            subtitle="Enter your account email and we will send a password reset link.",
            form_action="/forgot-password",
            button="Send reset link",
            show_email=True,
            email_val=email,
            error="The form expired. Please submit again.",
            status=403,
            request=request,
        )
    if not email.strip():
        return _auth_flow_page(
            page_title="Forgot password",
            eyebrow="Account recovery",
            heading="Reset your password.",
            subtitle="Enter your account email and we will send a password reset link.",
            form_action="/forgot-password",
            button="Send reset link",
            show_email=True,
            error="Enter your email address.",
            status=400,
            request=request,
        )
    u = accounts.get_user_by_email(email)
    if u and u["is_active"]:
        token = accounts.issue_token(u["id"], "reset_password", ttl_seconds=3600)
        reset_url = f"{_public_base_url(request)}/reset-password?token={token}"
        try:
            mailer.send_password_reset_email(u["email"], reset_url)
        except (OSError, RuntimeError, smtplib.SMTPException, MemError):
            logger.warning("password reset delivery failed for %s", u["id"], exc_info=True)
    return _auth_flow_page(
        page_title="Check your email",
        eyebrow="Account recovery",
        heading="Check your email.",
        subtitle="If an account exists for that address, we sent a password reset link.",
        notice="Reset links stay active for 1 hour.",
        show_form=False,
        request=request,
    )


@router.get("/reset-password")
def reset_password_page(request: Request):
    token = request.query_params.get("token", "").strip()
    if not accounts.peek_token(token, "reset_password"):
        return _auth_flow_page(
            page_title="Reset password",
            eyebrow="Account recovery",
            heading="Link expired.",
            subtitle="That password reset link is invalid or has already been used.",
            error="Request a new reset link below.",
            show_form=False,
            show_forgot=True,
            status=400,
            request=request,
        )
    return _auth_flow_page(
        page_title="Choose a new password",
        eyebrow="Account recovery",
        heading="Set a new password.",
        subtitle="Choose a strong password of at least 8 characters.",
        form_action="/reset-password",
        button="Save new password",
        token_val=token,
        show_password=True,
        pw_label="New password",
        pw_auto="new-password",
        request=request,
    )


@router.post("/reset-password")
def reset_password_submit(request: Request, token: str = Form(""), password: str = Form(""),
                          csrf: str = Form("")):
    _same_origin(request)
    clean_tok = token.strip()
    if not _check_login_csrf(request, csrf):
        return _auth_flow_page(
            page_title="Choose a new password",
            eyebrow="Account recovery",
            heading="Set a new password.",
            subtitle="Choose a strong password of at least 8 characters.",
            form_action="/reset-password",
            button="Save new password",
            token_val=clean_tok,
            show_password=True,
            pw_label="New password",
            pw_auto="new-password",
            error="The form expired. Please submit again.",
            status=403,
            request=request,
        )
    try:
        user = accounts.consume_reset_token(clean_tok, password)
    except MemError as e:
        return _auth_flow_page(
            page_title="Choose a new password",
            eyebrow="Account recovery",
            heading="Set a new password.",
            subtitle="Choose a strong password of at least 8 characters.",
            form_action="/reset-password",
            button="Save new password",
            token_val=clean_tok,
            show_password=True,
            pw_label="New password",
            pw_auto="new-password",
            error=str(e),
            status=400,
            request=request,
        )
    if not user:
        return _auth_flow_page(
            page_title="Reset password",
            eyebrow="Account recovery",
            heading="Link expired.",
            subtitle="That password reset link is invalid or has already been used.",
            error="Request a new reset link below.",
            show_form=False,
            show_forgot=True,
            status=400,
            request=request,
        )
    response = RedirectResponse("/login?notice=password_reset", 303,
                                headers={"Cache-Control": "no-store"})
    _clear_login_csrf(response)
    response.delete_cookie(oauth._SESSION_COOKIE, path="/",
                           secure=oauth._issuer().startswith("https"),
                           httponly=True, samesite="lax")
    return response


@router.post("/app/api/logout")
def logout(request: Request, user=Depends(require_user)):
    accept = request.headers.get("accept", "").lower()
    if "application/json" in accept:
        response: Response = JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})
    else:
        response = RedirectResponse("/login", 303)
    response.delete_cookie(oauth._SESSION_COOKIE, path="/",
                           secure=oauth._issuer().startswith("https"),
                           httponly=True, samesite="lax")
    return response


@router.get("/app/api/bootstrap")
def bootstrap(request: Request, user=Depends(require_user)):
    return {"user": {k: user.get(k) for k in ("name", "email")}, "csrf": _csrf(request),
            "projects": service.list_projects(), "content_limit": get_settings().content_max_chars,
            "proposals": service.proposal_counts(), "board": service.board_counts(),
            "handoffs": service.handoff_counts(), "usage": service.workspace_usage()}


@router.get("/app/api/account/export")
def account_export(user=Depends(require_user)):
    exp = transfer.export()

    def _chunks():
        for line in exp.iter_lines():
            yield line + "\n"

    return StreamingResponse(
        _chunks(),
        media_type="application/x-ndjson",
        headers={
            "Content-Disposition": 'attachment; filename="mayinsa-export.jsonl"',
            "Cache-Control": "no-store",
        },
    )


class DeleteAccount(BaseModel):
    password: str = Field(min_length=1, max_length=256)
    confirm: str


@router.post("/app/api/account/delete")
def account_delete(body: DeleteAccount, user=Depends(require_user)):
    if body.confirm.strip() != "DELETE":
        raise HTTPException(400, "Type DELETE to confirm account deletion.")
    try:
        accounts.delete_account(user["id"], body.password)
    except MemError as e:
        raise HTTPException(400, str(e)) from e
    response = JSONResponse({"deleted": True}, headers={"Cache-Control": "no-store"})
    response.delete_cookie(
        oauth._SESSION_COOKIE, path="/",
        secure=oauth._issuer().startswith("https"), httponly=True, samesite="lax",
    )
    return response


@router.get("/app/api/board")
def board_api(project: str | None = None, stage: str | None = None,
              agent: str | None = None, include_done: bool = False,
              user=Depends(require_user)):
    return service.board_overview(project=project, stage=stage, agent=agent,
                                  include_done=include_done)


class BoardStageUpdate(BaseModel):
    stage: Literal["open", "in_progress", "blocked", "done", "dropped"]
    blocked_on: str | None = None
    note: str | None = Field(default=None, max_length=240)


@router.post("/app/api/board/{project}/{item_no}/release")
def board_release_api(project: str, item_no: int, user=Depends(require_user)):
    with _as(user):
        return service.board_release(project, f"#{item_no}")


@router.post("/app/api/board/{project}/{item_no}/stage")
def board_stage_api(project: str, item_no: int, body: BoardStageUpdate,
                    user=Depends(require_user)):
    with _as(user):
        return service.board_stage(project, f"#{item_no}", body.stage,
                                   blocked_on=body.blocked_on, note=body.note)


@router.get("/app/api/handoffs")
def handoffs_api(project: str | None = None, include_acked: bool = False,
                 user=Depends(require_user)):
    return service.handoff_overview(project=project, include_acked=include_acked)


@router.post("/app/api/handoffs/{note_id}/ack")
def handoff_ack_api(note_id: str, user=Depends(require_user)):
    with _as(user):
        return service.handoff_ack(note_id)


@router.get("/app/api/proposals")
def proposals_digest(project: str | None = None, niche: str | None = None,
                     agent: str | None = None, since: str = "7d",
                     limit: int = Query(200, ge=1, le=500),
                     user=Depends(require_user)):
    return service.proposals(project=project, niche=niche, agent=agent,
                             since=since, limit=limit)


@router.get("/app/api/taxonomy")
def all_taxonomy(user=Depends(require_user)):
    projects = {}
    for p in service.list_projects():
        slug = p["slug"]
        projects[slug] = {"types": service.list_types(slug), "niches": service.list_niches(slug)}
    return {"projects": projects}


@router.get("/app/api/taxonomy/{project}")
def taxonomy(project: str, user=Depends(require_user)):
    return {"types": service.list_types(project), "niches": service.list_niches(project)}


@router.get("/app/api/memories")
def browse(project: str | None = None, type: str | None = None, niche: str | None = None,
           query: str = Query("", max_length=300), state: str = "active",
           offset: int = Query(0, ge=0), limit: int = Query(40, ge=1, le=100),
           kind: str | None = None, status: str | None = None, sort: str = "updated",
           user=Depends(require_user)):
    return service.browse(project=project, type=type, niche=niche, query=query,
                          state=state, offset=offset, limit=limit, kind=kind,
                          status=status, sort=sort)


@router.get("/app/api/memories/{memory_id}")
def detail(memory_id: str, user=Depends(require_user)):
    return service.get_item(memory_id)


@router.get("/app/api/items/{project}/{item_no}")
def open_item(project: str, item_no: int, follow: bool = True, user=Depends(require_user)):
    # Links and '#n' references name items, not versions: open the item as it is now
    # (or, follow=false, an item merged away as itself).
    return service.open_item(project, f"#{item_no}", follow=follow)


@router.get("/app/api/memories/{memory_id}/history")
def history(memory_id: str, before: str | None = None, paged: bool = False,
            user=Depends(require_user)):
    return service.history(memory_id, before=before, paged=paged)


class EditMemory(BaseModel):
    """What the reader and editor change. Anything left out stays as it is: a status
    change alone ("mark done", "put in force") is a valid edit."""
    content: str | None = Field(default=None, min_length=1)
    metadata: dict | None = None
    body: str | None = None  # "" clears it
    fields: dict | None = None  # impact/effort/confidence 1-5; null removes one
    status: str | None = None
    merged_into: str | None = None  # '#n' of this project
    subject: str | None = None  # the key a later write replaces


class NewMemory(BaseModel):
    content: str = Field(min_length=1)
    metadata: dict | None = None
    body: str | None = None
    fields: dict | None = None
    status: str | None = None
    project: str
    type: str
    niche: str | None = None
    subject: str | None = None


# The client a dashboard write records: the user's own sign-in, not a connector.
CLIENT = render.DASHBOARD_CLIENT


def _as(user):
    """Writes made here are the signed-in user's own, through the dashboard (not the
    browser's User-Agent the request arrived with), so a pack can tell them apart."""
    return identity.acting_as(identity.Caller(actor=user["email"], user_id=user["id"], client=CLIENT))


def _write_result(result):
    if result.status.value == "rejected":
        raise HTTPException(400, result.reason)
    return {**result.model_dump(), "note": service.in_dashboard_words(result)}


@router.post("/app/api/memories")
def remember(body: NewMemory, user=Depends(require_user)):
    # The dashboard is the user acting directly, never an agent's inference.
    with _as(user):
        return _write_result(service.remember(**body.model_dump(), source="dashboard",
                                              created_by=user["email"], origin="user"))


@router.patch("/app/api/memories/{memory_id}")
def edit(memory_id: str, body: EditMemory, user=Depends(require_user)):
    row = service.get_memory(memory_id)
    changes = body.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(400, "Nothing to change.")
    # The reader edits the version it shows. If an agent (or another tab) wrote a newer
    # one meanwhile, saving would silently overwrite it: refuse, so the user sees it first.
    if row["expired_at"] is not None:
        raise HTTPException(409, "This memory was changed or archived since you opened it. "
                                 "Open the latest version, then make your change.")
    with _as(user):
        return _write_result(service.update(memory_id, project=row["project"], **changes,
                                            source="dashboard", actor=user["email"],
                                            origin="user"))


@router.post("/app/api/memories/{memory_id}/archive")
def archive(memory_id: str, user=Depends(require_user)):
    service.get_memory(memory_id)
    return service.forget(memory_id, actor=user["email"])


@router.get("/app/api/connections")
def connections(user=Depends(require_user)):
    return service.connections(user["id"])


@router.delete("/app/api/connections/{client_id}")
def revoke(client_id: str, user=Depends(require_user)):
    return service.revoke_connection(user["id"], client_id)


def _public_base_url(request: Request) -> str:
    """Public base URL shown in agent setup snippets: normalized https://<DOMAIN> in
    production, or the actual request base URL (with its port) during local development."""
    d = (get_settings().domain or "").strip().lower().rstrip("/")
    host = (urlsplit(f"//{d}").hostname or "") if d else ""
    if host and host not in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
        return f"https://{d}"
    return str(request.base_url).rstrip("/")


@router.get("/app/api/agent-keys")
def agent_keys_list(request: Request, user=Depends(require_user)):
    base = _public_base_url(request)
    return {
        "keys": service.list_agent_keys(),
        "endpoint": f"{base}/mcp",
        "base_url": base,
        "app": names.APP,
    }


class NewAgentKey(BaseModel):
    agent: str = Field(min_length=1, max_length=80)
    default_project: str | None = Field(default=None, max_length=128)
    default_niche: str | None = Field(default=None, max_length=256)


@router.post("/app/api/agent-keys")
def create_agent_key(body: NewAgentKey, user=Depends(require_user)):
    return service.create_agent_key(
        body.agent,
        default_project=body.default_project,
        default_niche=body.default_niche,
        actor=user["email"],
    )


@router.delete("/app/api/agent-keys/{key_id}")
def revoke_agent_key(key_id: str, user=Depends(require_user)):
    return service.revoke_agent_key(key_id, actor=user["email"])


class NewProject(BaseModel):
    title: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=500)
    preset: Literal["default", "gtm"] = "default"


@router.post("/app/api/projects")
def create_project(body: NewProject, user=Depends(require_user)):
    return service.create_library_project(body.title, body.description, body.preset)


class NewCategory(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    kind: Literal["type", "niche"]
    # what a new type holds; the kind decides how agents see it (pinned, listed, ...)
    holds: Literal["rule", "item", "record", "note", "pointer"] = "note"


@router.post("/app/api/taxonomy/{project}")
def create_category(project: str, body: NewCategory, user=Depends(require_user)):
    # Require an existing project; a typo must not silently create another library.
    service.list_types(project)
    if body.kind == "niche":
        return service.create_niche(project, body.name)
    # A rule is in every pack: keep each one short (as the presets' rule types do).
    return service.create_type(project, body.name, kind=body.holds,
                               subject_keys=["topic"] if body.holds == "rule" else None,
                               char_limit=400 if body.holds == "rule" else None)
