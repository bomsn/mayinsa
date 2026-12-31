"""The pages before a person is signed in: sign in, sign up, confirm an address, and choose a
new password. Every form carries a one-hour secret that its cookie must match."""

from __future__ import annotations

import secrets
from typing import Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from starlette.background import BackgroundTask

from .. import identity, names
from ..config import get_settings
from ..core import account_mail, accounts, service
from ..core.errors import EmailNotVerified, MemError
from . import closed_door, sessions
from .web_pages import page

router = APIRouter()
# Named for the product, as the session cookie is.
_LOGIN_CSRF_COOKIE = f"{names.APP}_login_csrf"


def _check_csrf(request: Request, csrf: str) -> bool:
    expected = request.cookies.get(_LOGIN_CSRF_COOKIE, "")
    return bool(expected and csrf and identity.same_secret(csrf, expected))


def _form_page(request: Request, name: str, status: int, **values: Any) -> HTMLResponse:
    """A page with a form on it. A second tab keeps the first one's secret, or opening it
    would break the form already on screen."""
    existing = request.cookies.get(_LOGIN_CSRF_COOKIE, "")
    nonce = existing if len(existing) >= 20 else secrets.token_urlsafe(32)
    response = page(name, nonce=nonce, **values)
    response.status_code = status
    sessions.set_cookie(response, _LOGIN_CSRF_COOKIE, nonce, 3600)
    return response


def _signed_in(user: dict) -> Response:
    response = RedirectResponse("/app", 303, headers={"Cache-Control": "no-store"})
    sessions.sign_in(response, user)
    sessions.clear_cookie(response, _LOGIN_CSRF_COOKIE)
    return response


def _shown(on: bool) -> str:
    return "" if on else "hidden"


# What each step of an email flow says. A refusal is the same step with some of it replaced.
_CONFIRM: dict[str, Any] = {
    "page_title": "Verify email",
    "heading": "Verify your email.",
    "subtitle": "Enter the password you chose when you signed up. If you did not sign up "
                "yourself, choose your own password instead.",
    "form_action": "/verify-email", "button": "Verify & open workspace",
    "password": "Password", "pw_auto": "current-password", "show_forgot": True,
}
_DEAD_CONFIRM: dict[str, Any] = {
    "page_title": "Verify email", "heading": "Link expired.",
    "subtitle": "That verification link is invalid or has already been used.",
    "show_resend": True, "status": 400,
}
_RESEND: dict[str, Any] = {
    "page_title": "Resend verification",
    "heading": "Resend verification link.",
    "subtitle": "Enter your email address and we will send a fresh link if your account is "
                "still unverified.",
    "form_action": "/resend-verification", "button": "Send verification link", "ask_email": True,
}
_FORGOT: dict[str, Any] = {
    "page_title": "Forgot password",
    "heading": "Reset your password.",
    "subtitle": "Enter your account email and we will send a password reset link.",
    "form_action": "/forgot-password", "button": "Send reset link", "ask_email": True, "art": "key",
}
_RESET: dict[str, Any] = {
    "page_title": "Choose a new password",
    "heading": "Set a new password.",
    "subtitle": "Choose a strong password of at least 8 characters. Saving it signs you out "
                "everywhere: connect your apps again and make new agent keys.",
    "form_action": "/reset-password", "button": "Save new password",
    "password": "New password", "pw_auto": "new-password", "art": "key",
}
_DEAD_RESET: dict[str, Any] = {
    "page_title": "Reset password", "heading": "Link expired.",
    "subtitle": "That password reset link is invalid or has already been used.",
    "show_forgot": True, "forgot_text": "Send me a new link", "art": "key", "status": 400,
}
# A server that only keeps the memory: the apps are where it is read and changed.
_HOME: dict[str, Any] = {
    "page_title": "Signed in", "heading": "You're signed in.",
    "form_action": "/sign-out", "button": "Sign out", "art": "connect", "back": False,
}
_FORM_EXPIRED = {"error": "The form expired. Please submit again.", "status": 403}


def _step(request: Request, step: dict[str, Any], **changes: Any) -> HTMLResponse:
    p = {**step, **changes}
    password, email = p.get("password"), p.get("ask_email", False)
    new = p.get("pw_auto") == "new-password"
    return _form_page(
        request, "auth_flow.html", p.get("status", 200),
        page_title=p["page_title"], heading=p["heading"],
        subtitle=p["subtitle"], subtitle_email=p.get("subtitle_email", ""),
        subtitle_email_hidden=_shown("subtitle_email" in p),
        subtitle_after=p.get("subtitle_after", ""),
        notice=p.get("notice", ""), error=p.get("error", ""),
        form_action=p.get("form_action", ""), form_hidden=_shown("form_action" in p),
        art=p.get("art", "letter"), button=p.get("button", "Continue"), token_val=p.get("token", ""),
        email_hidden=_shown(email), email_val=p.get("email", ""),
        email_autofocus="autofocus" if email else "", email_required="required" if email else "",
        email_disabled="" if email else "disabled",
        pw_hidden=_shown(bool(password)), pw_label=password or "", pw_auto=p.get("pw_auto", ""),
        pw_autofocus="autofocus" if password and not email else "",
        pw_attrs="minlength=8 maxlength=72" if password and new else "",
        pw_required="required" if password else "", pw_disabled="" if password else "disabled",
        resend_hidden=_shown(p.get("show_resend", False)),
        forgot_aux_hidden=_shown(p.get("show_forgot", False)), forgot_text=p.get("forgot_text", "Forgot password?"),
        back_hidden=_shown(p.get("back", True)),
    )


def _login_page(request: Request, error: str = "", mode: str = "login", status: int = 200,
                notice: str = "", show_resend: bool = False, email: str = "") -> HTMLResponse:
    open_signup = get_settings().open_signup
    signup = mode == "signup" and open_signup
    return _form_page(
        request, "login.html", status, error=error, notice=notice,
        page_title="Create account" if signup else "Sign in",
        heading="Create your account" if signup else "Welcome back.",
        subtitle=("Next you connect your AI apps, and they start remembering." if signup
                  else "Your apps kept everything you told them."),
        button="Create account" if signup else "Sign in",
        pw_auto="new-password" if signup else "current-password",
        pw_attrs="minlength=8 maxlength=72" if signup else "",
        pw_hint="At least 8 characters" if signup else "", pw_hint_hidden=_shown(signup),
        form_action="/login?mode=signup" if signup else "/login",
        email_val=email, mode="signup" if signup else "login",
        switch_url="/login" if signup else "/login?mode=signup",
        switch_text=("Already have an account? Sign in" if signup else
                     "New here? Create an account" if open_signup else ""),
        forgot_hidden=_shown(not signup), resend_hidden=_shown(show_resend),
    )


_LOGIN_NOTICES = {
    "password_reset": "Your password has been updated. Sign in with your new password.",
    "deleted": "Your account and workspace data have been permanently deleted.",
}


@router.get("/")
@router.get("/app")
def home(request: Request):
    """Where signing in leads on a server without an interface of its own."""
    user = sessions.person(request)
    if not user:
        return RedirectResponse("/login", 303)
    shown = _step(request, _HOME, subtitle=(
        f"{user['email']} can now connect AI apps to this memory. Give each app this address: "
        f"{sessions.public_base_url(request)}/mcp"))
    sessions.tell_website(request, shown)
    return shown


@router.get(closed_door.PATH)
def connect_again():
    """Where an AI sends the person of an app that lost its connection."""
    return RedirectResponse("/app", 303)


@router.post("/sign-out")
def sign_out(request: Request, csrf: str = Form("")):
    sessions.require_same_origin(request)
    if not _check_csrf(request, csrf):
        return RedirectResponse("/app", 303)
    response = RedirectResponse("/login", 303)
    sessions.sign_out(request, response)
    return response


@router.get("/login")
def login_page(request: Request):
    if sessions.person(request):
        return RedirectResponse("/app", 303)
    notice = _LOGIN_NOTICES.get(request.query_params.get("notice", ""), "")
    shown = _login_page(request, mode=request.query_params.get("mode", "login"), notice=notice)
    sessions.forget(shown)
    return shown


@router.post("/login")
def login(request: Request, email: str = Form(""), password: str = Form(""),
          csrf: str = Form(""), mode: str = Form("login")):
    sessions.require_same_origin(request)
    if not _check_csrf(request, csrf):
        return _login_page(request, "The sign-in page expired. Please try again.", mode, 403, email=email)
    if not email.strip() or not password:
        return _login_page(request, "Enter your email and password.", mode, 400, email=email)
    try:
        if mode == "signup":
            return _sign_up(request, email, password)
        user = accounts.authenticate(email, password, known_user_id=sessions.known_user_id(request))
    except EmailNotVerified as e:
        return _login_page(request, str(e), mode, 403, show_resend=True, email=email)
    except MemError as e:
        return _login_page(request, str(e), mode, 400, email=email)
    return _signed_in(user) if user else _login_page(request, sessions.wrong_password(), mode, 401)


def _sign_up(request: Request, email: str, password: str) -> Response:
    if not get_settings().open_signup:
        return _login_page(request, "Account creation is closed.", "login", 403, email=email)
    user = accounts.create_user(email, password)
    service.provision_workspace(user["id"])
    if user["email_verified"] or not get_settings().require_email_verification:
        return _signed_in(user)
    if account_mail.send_confirmation(user, sessions.public_base_url(request)):
        return _step(request, {
            "page_title": "Check your email",
            "heading": "Check your email.", "subtitle": "We sent a confirmation link to",
            "subtitle_email": user["email"], "subtitle_after": ".",
            "notice": "Open the link in your inbox to verify your email and open your workspace.",
            "show_resend": True})
    return _step(request, {
        "page_title": "Verify email", "heading": "Account created.",
        "subtitle": "Account created for", "subtitle_email": user["email"],
        "subtitle_after": ", but we could not reach the mail server.",
        "error": "We could not send your verification link right now. Use resend below to try again.",
        "show_resend": True, "status": 503})


@router.get("/verify-email")
def verify_email_page(request: Request):
    token = request.query_params.get("token", "").strip()
    if not accounts.peek_token(token, "verify_email"):
        return _step(request, _DEAD_CONFIRM)
    return _step(request, _CONFIRM, token=token)


@router.post("/verify-email")
def verify_email_submit(request: Request, token: str = Form(""), password: str = Form(""),
                        csrf: str = Form("")):
    sessions.require_same_origin(request)
    token = token.strip()
    if not _check_csrf(request, csrf):
        return _step(request, _CONFIRM, token=token, **_FORM_EXPIRED)
    try:
        user = accounts.confirm_email(token, password)
    except MemError as e:
        return _step(request, _CONFIRM, token=token, error=str(e), status=401)
    return _signed_in(user) if user else _step(request, _DEAD_CONFIRM)


def _mail_a_link(request: Request, step: dict[str, Any], sent: dict[str, Any], send, email: str,
                 csrf: str) -> Response:
    """Answer the same, and as fast, whether or not the address has an account: the mail goes
    out after the answer. The account is looked up before it, or an outage would be answered
    with "we sent it"."""
    sessions.require_same_origin(request)
    if not _check_csrf(request, csrf):
        return _step(request, step, email=email, **_FORM_EXPIRED)
    if not email.strip():
        return _step(request, step, error="Enter your email address.", status=400)
    user = accounts.get_user_by_email(email)
    response = _step(request, {"page_title": "Check your email",
                               "heading": "Check your email.", **sent})
    response.background = BackgroundTask(send, user, sessions.public_base_url(request))
    return response


@router.get("/resend-verification")
def resend_verification_page(request: Request):
    return _step(request, _RESEND)


@router.post("/resend-verification")
def resend_verification_submit(request: Request, email: str = Form(""), csrf: str = Form("")):
    return _mail_a_link(request, _RESEND, {
        "subtitle": "If an unverified account exists for that address, we sent a verification link.",
        "notice": "Links stay active for 24 hours."}, account_mail.resend_confirmation, email, csrf)


@router.get("/forgot-password")
def forgot_password_page(request: Request):
    return _step(request, _FORGOT)


@router.post("/forgot-password")
def forgot_password_submit(request: Request, email: str = Form(""), csrf: str = Form("")):
    return _mail_a_link(request, _FORGOT, {
        "subtitle": "If an account exists for that address, we sent a password reset link.",
        "notice": "Reset links stay active for 1 hour."}, account_mail.send_reset, email, csrf)


@router.get("/reset-password")
def reset_password_page(request: Request):
    token = request.query_params.get("token", "").strip()
    if not accounts.peek_token(token, "reset_password"):
        return _step(request, _DEAD_RESET)
    return _step(request, _RESET, token=token)


@router.post("/reset-password")
def reset_password_submit(request: Request, token: str = Form(""), password: str = Form(""),
                          csrf: str = Form("")):
    sessions.require_same_origin(request)
    token = token.strip()
    if not _check_csrf(request, csrf):
        return _step(request, _RESET, token=token, **_FORM_EXPIRED)
    try:
        user = accounts.consume_reset_token(token, password)
    except MemError as e:
        return _step(request, _RESET, token=token, error=str(e), status=400)
    if not user:
        return _step(request, _DEAD_RESET)
    response = RedirectResponse("/login?notice=password_reset", 303,
                                headers={"Cache-Control": "no-store"})
    sessions.clear_cookie(response, _LOGIN_CSRF_COOKIE)
    sessions.forget(response)
    return response
