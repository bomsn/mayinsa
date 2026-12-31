"""The pages a person sees while connecting an app: sign in, sign up, allow, and what
went wrong. Escaped here, with nothing loaded from another site and one script of our own,
which keeps a form from being sent twice."""

from __future__ import annotations

import html
from urllib.parse import urlsplit

from fastapi.responses import HTMLResponse

from .. import names
from ..config import get_settings
from .web_pages import with_versions

# Hardening for these pages: no script but our own file, no framing, and nothing but our own
# stylesheet, font and pictures, so an escaped-or-not client_name can't execute or exfiltrate.
# NOTE: deliberately NO `form-action` - the login/consent forms POST here and we 302 to the
# external OAuth callback (claude.ai/chatgpt.com/...); browsers enforce form-action across the
# redirect chain, so pinning it to 'self' would block the entire OAuth flow. XSS is already
# closed by html.escape + `default-src 'none'`; form-action would add nothing but breakage.
SEC_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; font-src 'self'; "
        "base-uri 'none'; frame-ancestors 'none'"
    ),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    # not "no-referrer": with it a browser sends "Origin: null" on these forms' own POST,
    # and the check that a request comes from our own pages refuses everybody
    "Referrer-Policy": "same-origin",
    "Cache-Control": "no-store",
}


def respond(body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(with_versions(body), status_code=status, headers=SEC_HEADERS)


_HEAD = """<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><meta name=theme-color content="#4a0d22">
<title>{product}</title><link rel="icon" type="image/svg+xml" href="/assets/mark.svg"><link rel="stylesheet" href="/assets/sign-in.css"><script src="/assets/busy.js" defer></script>
</head><body class=connect><main class=card><img class=art src="/assets/{art}.webp" alt="">"""

_PAGE = _HEAD + """<h1>{heading}</h1><p class=c>{sub}</p><p class=r>Afterwards you go back to <b>{back_to}</b></p>{error}
<form method=post action="{action}"><input type=hidden name=rid value="{rid}">{name_field}
<label for=oa-email>Email address</label>
<input id=oa-email type=email name=email value="{email_val}" placeholder="you@example.com" autocomplete=username autofocus required>
<label for=oa-pw>Password</label>
<input id=oa-pw type=password name=password autocomplete={pw_auto}{pw_attrs} required>
<button type=submit data-busy="Connecting&hellip;">{button}</button></form>
{links}<p class=alt>{alt}</p></main></body></html>"""

CONSENT_PAGE = _HEAD + """<h1>Connect this app?</h1>
<p class=c><b>{client_name}</b> {wants}</p>
<p class=r>Afterwards you go back to <b>{back_to}</b><small>{redirect}</small></p>
<form method=post action="/oauth/consent"><input type=hidden name=rid value="{rid}">
<button type=submit data-busy="Connecting&hellip;">Allow &amp; connect</button></form>
<p class=alt>Signed in as <!--email_off-->{email}<!--/email_off-->. Didn\u2019t ask for this? Close this page and nothing is connected.</p></main></body></html>"""

_MESSAGE_PAGE = _HEAD + """<h1>{heading}</h1><p class=c>{body}</p><p class=alt>{alt}</p></main></body></html>"""


def _place(redirect_uri: str) -> str:
    host = urlsplit(redirect_uri).hostname or ""
    return "an app on this computer" if host in ("localhost", "127.0.0.1", "::1") else host


def sign_in(mode: str, rid: str, client_name: str, redirect_uri: str, error: str = "",
            email_val: str = "") -> str:
    """Signing in here connects the app at once, so the page names where the access goes: the
    app's name is only what it calls itself."""
    back_to = html.escape(_place(redirect_uri))
    cn, rid = html.escape(client_name), html.escape(rid)
    err = f'<p class=error>{html.escape(error)}</p>' if error else ""
    product = html.escape(names.DISPLAY_NAME)
    ev = html.escape(email_val, quote=True)
    sub = f"<b>{cn}</b> wants to connect to your {product} memory."
    signup_on = get_settings().open_signup
    if mode == "signup":
        alt = f'Already have an account? <a href="/signup?rid={rid}&amp;login=1">Sign in</a>'
        name_field = '<label for=oa-name>Name (optional)</label><input id=oa-name name=name placeholder="Your name">'
        return _PAGE.format(heading="Create your account", sub=sub, error=err, action="/oauth/signup",
                            rid=rid, name_field=name_field, email_val=ev,
                            button="Create account & connect", pw_auto="new-password",
                            pw_attrs=" minlength=8 maxlength=72", links="", alt=alt, product=product, back_to=back_to, art="connect")
    alt = (f'New here? <a href="/signup?rid={rid}">Create an account</a>' if signup_on else "")
    links = ('<p class=links><a href="/forgot-password">Forgot password?</a> '
             '<a href="/resend-verification">Confirm your email</a></p>')
    return _PAGE.format(heading=f"Sign in to {product}", sub=sub, error=err, action="/oauth/login",
                        rid=rid, name_field="", email_val=ev, button="Sign in & connect", pw_auto="current-password",
                        pw_attrs="", links=links, alt=alt, product=product, back_to=back_to, art="connect")


_AN_APP_WANTS = f"wants to read what you saved in {names.DISPLAY_NAME} and save new memories for you."


def consent(rid: str, client_name: str, redirect_uri: str, email: str, *,
            wants: str | None = None) -> str:
    """``wants``: what it asks for, when it is no app (``extensions.Connection``)."""
    return CONSENT_PAGE.format(
        wants=html.escape(wants or _AN_APP_WANTS), product=html.escape(names.DISPLAY_NAME), art="connect", back_to=html.escape(_place(redirect_uri)),
        rid=html.escape(rid), client_name=html.escape(client_name),
        redirect=html.escape(redirect_uri), email=html.escape(email))


def message(heading: str, body: str, alt: str = "", status: int = 200, art: str = "letter") -> HTMLResponse:
    """``body`` and ``alt`` are HTML: what goes into them is already escaped."""
    return respond(_MESSAGE_PAGE.format(product=html.escape(names.DISPLAY_NAME), art=art,
                                        heading=html.escape(heading), body=body, alt=alt), status)


def notice(heading: str, body: str, alt: str = "", status: int = 400) -> HTMLResponse:
    return message(heading, html.escape(body), alt, status, art="lost")


def refused(detail: str) -> HTMLResponse:
    """The app asked in a way that can't be answered: the person hears what to do, its developer why."""
    return notice("This app could not connect", f"Remove {names.DISPLAY_NAME} from the app, then add it again.",
                  f"For the app\u2019s developer: {html.escape(detail)}")


def too_many_apps(refused: Exception) -> HTMLResponse:
    said = str(refused)
    return notice("Too many connected apps",
                  f"{said[0].upper()}{said[1:]}, then connect again from your app.", status=409,
                  alt='<a href="/app">Open your connected apps</a>')
