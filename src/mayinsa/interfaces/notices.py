"""What somebody gets instead of an answer: a page for a person, a line for a program.

Asked too often, storage that cannot be reached, a mistake of ours. An outage is always said
as one: it never looks like an empty memory and never signs anybody out.
"""

from __future__ import annotations

import base64
import hashlib
from collections.abc import MutableMapping
from dataclasses import dataclass
from html import escape
from typing import Any

from starlette.responses import HTMLResponse, JSONResponse, Response

from .. import names

# On every page and answer the browser interface gives.
BROWSER_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; "
                               "img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'; "
                               "form-action 'self'; object-src 'none'",
    "X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin", "Cache-Control": "no-store",
}
BROWSER_PATHS = frozenset({
    "/", "/login", "/app", "/sign-out", "/verify-email", "/resend-verification",
    "/forgot-password", "/reset-password",
})
_PAGES = BROWSER_PATHS | {"/authorize", "/signup"}

# Whole without its picture and font: they come from the same server, which may be the one in trouble.
_STYLE = (
    "@font-face{font-family:'Mona Sans';src:url('/assets/fonts/mona-sans.woff2') format('woff2');"
    "font-weight:200 900;font-stretch:75% 125%;font-display:swap}*{box-sizing:border-box;margin:0}"
    "body{display:flex;align-items:center;justify-content:center;min-height:100vh;padding:24px 14px;"
    "font:440 17px/1.5 'Mona Sans',system-ui,sans-serif;color:#2a0c18;background:"
    "linear-gradient(#4a0d2280,#4a0d22e6),#4a0d22 url('/assets/harbour.webp') 50% 22%/cover}"
    ".card{width:100%;max-width:460px;padding:36px 34px 34px;border-radius:32px;background:#fbf5f1;"
    "box-shadow:0 40px 90px -30px #1f040d}h1{font-size:33px;font-weight:800;font-stretch:118%;"
    "line-height:1.06;letter-spacing:-.034em}p{margin:14px 0 26px;color:#6b4350}"
    "a{display:flex;align-items:center;justify-content:center;min-height:58px;border-radius:16px;"
    "background:#f7b02c;color:inherit;font-size:18px;font-weight:740;text-decoration:none}"
    "a:hover{background:#ffc658}a:focus-visible{outline:3px solid #4a0d22;outline-offset:3px}"
)
_STYLE_HASH = (
    "'sha256-"
    + base64.b64encode(hashlib.sha256(_STYLE.encode("utf-8")).digest()).decode("ascii")
    + "'"
)
HEADERS = {
    **BROWSER_HEADERS,
    "Content-Security-Policy": (
        f"default-src 'self'; script-src 'self'; style-src 'self' {_STYLE_HASH}; "
        "img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'; "
        "form-action 'self'; object-src 'none'"
    ),
}


@dataclass(frozen=True)
class Notice:
    status: int
    heading: str
    text: str
    line: str  # what a program is told
    link: tuple[str, str]  # where to go from the page, and its words
    error: str | None = None  # the name OAuth clients know it by (RFC 6749)
    retry_after: int | None = None

    @property
    def page(self) -> str:
        href, words = self.link
        return (
            "<!doctype html><html><head><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<meta name=color-scheme content=light><title>{escape(self.heading)}</title>"
            f"<style>{_STYLE}</style></head><body><main class=card><h1>{escape(self.heading)}</h1>"
            f"<p>{escape(self.text)}</p><a href='{href}'>{escape(words)}</a></main></body></html>"
        )


TOO_MANY = Notice(
    429, "Too many attempts", "Please wait a minute before trying again.",
    "rate limit exceeded", ("/login", "Back to sign in"), retry_after=60)
NOT_FOR_YOU = Notice(
    403, "Not for this connection", "This connection was made for something else.",
    "this connection was made for something else and does not reach this address",
    ("/app", "Open your connected apps"),
    error="insufficient_scope")
UNAVAILABLE = Notice(
    503, f"{names.DISPLAY_NAME} is not available right now",
    "Nothing is wrong with your account. Please try again in a minute.",
    "memory is unavailable right now, which says nothing about what is stored; "
    "try again in a minute",
    ("", "Try again"), error="temporarily_unavailable", retry_after=30)
FAILED = Notice(
    500, "Something went wrong", "The mistake is on our side and has been noted. "
    "Please try again.",
    "the server failed on this request; it has been noted", ("", "Try again"),
    error="server_error")


def wants_page(path: str, accept: str) -> bool:
    if path.startswith(("/v1", "/mcp", "/app/api/", "/unlock/api/")):
        return False
    accept = accept.lower()
    return "text/html" in accept or "application/xhtml+xml" in accept or path in _PAGES


def answer(notice: Notice, scope: MutableMapping[str, Any]) -> Response:
    """The notice in the form whoever asked can read."""
    retry = {} if notice.retry_after is None else {"Retry-After": str(notice.retry_after)}
    accept = dict(scope.get("headers") or []).get(b"accept", b"").decode("latin1")
    if wants_page(scope.get("path", ""), accept):
        return HTMLResponse(notice.page, status_code=notice.status, headers={**HEADERS, **retry})
    body = {"detail": notice.line}
    if notice.error:
        body |= {"error": notice.error, "error_description": notice.line}
    return JSONResponse(body, status_code=notice.status,
                        headers={**BROWSER_HEADERS, **retry})
