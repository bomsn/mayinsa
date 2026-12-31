"""This site's own address, and the cookies its pages sign people in with.

Two signed cookies. One says who is signed in, until they sign out. The other only says
that this browser has signed in to an account before: it opens nothing by itself, and keeps
strangers' wrong guesses from shutting the owner out of their own account.

A third one is for the public website on the address above this one: a bare "1" that lets it
offer the way back in instead of a sign-in link. Nothing here ever reads it as a sign-in.
"""

from __future__ import annotations

import hashlib
import secrets
import time
from typing import Any
from urllib.parse import urlsplit

import jwt
from fastapi import HTTPException, Request
from fastapi.responses import Response

from .. import names
from ..config import get_settings
from ..core import accounts, oauth_state, workspaces
from . import entrance

# Named for the product: on a development host every app on localhost shares one cookie
# jar whatever its port, and a bare "session" would be overwritten by another app's.
SESSION_COOKIE = f"{names.APP}_session"
KNOWN_COOKIE = f"{names.APP}_known"
HERE_COOKIE = f"{names.APP}_here"
_KNOWN_TTL = 365 * 24 * 3600
# Small clock-skew leeway (seconds) for PyJWT's iat/exp checks so a tiny NTP or VM
# backward clock step right after login or token minting never rejects a fresh session.
JWT_LEEWAY = 30
_ended = oauth_state.Store("ended_session")


def issuer() -> str:
    d = (get_settings().domain or "localhost").strip().lower().rstrip("/")
    host = urlsplit(f"//{d}").hostname
    scheme = "http" if host in ("localhost", "127.0.0.1", "::1", None) else "https"
    return f"{scheme}://{d}"


def public_base_url(request: Request) -> str:
    iss = issuer()
    if iss.startswith("https://"):
        return iss
    return str(request.base_url).rstrip("/")


def same_origin(request: Request) -> bool:
    """Whether a form came from this site's own pages. On a public HTTPS deployment only
    ``https://<DOMAIN>`` is trusted, never the plain ``http://<DOMAIN>`` that nginx forwards
    on loopback; a local run also allows the request's own URL."""
    origin = request.headers.get("origin")
    ours = {issuer()} | (set() if issuer().startswith("https://")
                         else {str(request.base_url).rstrip("/")})
    if origin and origin not in ours:
        return False
    return request.headers.get("sec-fetch-site") != "cross-site"


def require_same_origin(request: Request) -> None:
    if not same_origin(request):
        raise HTTPException(403, "This request must come from this site's own pages.")


def jwt_key() -> bytes:
    # Derive a fixed 32-byte HMAC key from the configured secret so any secret length
    # is cryptographically adequate for HS256 (RFC 7518, 3.2).
    return hashlib.sha256(get_settings().jwt_secret.encode()).digest()


def signed(kind: str, about: str, ttl: int, **more: Any) -> str:
    """A note this server alone can write, for a cookie."""
    now = int(time.time())
    return jwt.encode({"typ": kind, "sub": about, **more, "iat": now, "exp": now + ttl},
                      jwt_key(), algorithm="HS256")


def claims_of(kind: str, token: str | None) -> dict[str, Any] | None:
    """What such a note says, or None when it is over, or of another kind."""
    if not token:
        return None
    try:
        c = jwt.decode(token, jwt_key(), algorithms=["HS256"], leeway=JWT_LEEWAY)
        return c if c.get("typ") == kind and c.get("sub") else None
    except (jwt.PyJWTError, ValueError):
        return None


def mint_session(user_id: str, session_version: int = 1) -> str:
    # jti: two browsers signed in within one second are still two sessions
    return signed("session", user_id, get_settings().session_ttl, sv=session_version,
                   jti=secrets.token_urlsafe(12))


def session_user_id(token: str | None) -> str | None:
    c = claims_of("session", token)
    return c["sub"] if c else None


def signed_in(request: Request) -> dict | None:
    """The account this browser is signed in to: still active, not signed out here, and not
    signed out everywhere since (a new password does that)."""
    token = request.cookies.get(SESSION_COOKIE)
    claims = claims_of("session", token)
    user = accounts.get_user(claims["sub"]) if claims else None
    if not (user and user["is_active"]):
        return None
    if (1 if claims.get("sv") is None else claims["sv"]) != user["session_version"]:
        return None
    if _ended.get(token) or not entrance.now().still_open(request, user):
        return None
    return user


def person(request: Request) -> dict | None:
    """Whoever is signed in here, with the workspace they work in."""
    user = signed_in(request)
    workspace_id = workspaces.personal_id(user["id"]) if user else None
    return {**user, "workspace_id": workspace_id} if user and workspace_id else None


def known_user_id(request: Request) -> str | None:
    """The account that signed in from this browser before, for ``accounts.authenticate``."""
    c = claims_of("known", request.cookies.get(KNOWN_COOKIE))
    return c["sub"] if c else None


def wrong_password() -> str:
    """The same words whether the account exists, the password is wrong or sign-in is paused."""
    limits = get_settings()
    if limits.login_max_attempts <= 0 or limits.login_lockout_seconds <= 0:
        return "Incorrect email or password."
    minutes = max(1, round(limits.login_lockout_seconds / 60))
    return (f"Incorrect email or password. After {limits.login_max_attempts} wrong tries sign-in "
            f"pauses for {minutes} minutes. Choosing a new password opens it right away.")


def set_cookie(response: Response, name: str, value: str, max_age: int) -> None:
    response.set_cookie(name, value, max_age=max_age, httponly=True,
                        secure=issuer().startswith("https"), samesite="lax", path="/")


def clear_cookie(response: Response, name: str) -> None:
    response.delete_cookie(name, httponly=True, secure=issuer().startswith("https"),
                           samesite="lax", path="/")


def _website() -> str | None:
    """The public website this server's address lies under, the only place a cookie can be
    shared with (app.example.com and example.com)."""
    site = get_settings().static_site_domain.strip().lower()
    host = urlsplit(issuer()).hostname or ""
    return site if site and host.endswith(f".{site}") else None


def tell_website(request: Request, response: Response) -> None:
    """For a browser that signed in before the website could be told, or lost the note."""
    if not request.cookies.get(HERE_COOKIE):
        _tell_website(response)


def _tell_website(response: Response) -> None:
    if site := _website():
        response.set_cookie(HERE_COOKIE, "1", max_age=get_settings().session_ttl, domain=site,
                            secure=issuer().startswith("https"), samesite="lax", path="/")


def forget(response: Response) -> None:
    """Take the session out of this browser, and the website's note with it."""
    clear_cookie(response, SESSION_COOKIE)
    if site := _website():
        response.delete_cookie(HERE_COOKIE, domain=site, path="/", samesite="lax",
                               secure=issuer().startswith("https"))


def sign_in(response: Response, user: dict) -> None:
    set_cookie(response, SESSION_COOKIE, mint_session(user["id"], user["session_version"]),
               get_settings().session_ttl)
    _tell_website(response)
    set_cookie(response, KNOWN_COOKIE, signed("known", user["id"], _KNOWN_TTL), _KNOWN_TTL)


def sign_out(request: Request, response: Response) -> None:
    """End this browser's session on the server too, so a copy of its cookie is worth
    nothing. Other browsers and connected apps stay as they are."""
    token = request.cookies.get(SESSION_COOKIE)
    claims = claims_of("session", token)
    if claims:
        _ended[token] = {"exp": claims["exp"] + JWT_LEEWAY}
    forget(response)
