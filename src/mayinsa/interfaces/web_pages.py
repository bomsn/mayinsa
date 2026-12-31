"""The HTML files under ``web/``, filled in for one answer."""

from __future__ import annotations

import hashlib
import html
import re
from pathlib import Path
from urllib.parse import urlsplit

from fastapi.responses import HTMLResponse

from .. import names
from ..config import get_settings
from .notices import BROWSER_HEADERS

ASSETS = Path(__file__).with_name("web")
_ASSET_HASH_CACHE: dict[str, tuple[int, int, str]] = {}
_TOKEN_RE = re.compile(r"\{\{(\w+)\}\}")
_LINKED_RE = re.compile(r'((?:src|href)=")/assets/([\w.-]+)(?=["#])')


def _asset_version(asset: str) -> str:
    path = ASSETS / asset
    st = path.stat()
    cached = _ASSET_HASH_CACHE.get(asset)
    if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2]
    ver = hashlib.sha256(path.read_bytes()).hexdigest()[:12]
    _ASSET_HASH_CACHE[asset] = (st.st_mtime_ns, st.st_size, ver)
    return ver


def with_versions(body: str) -> str:
    """A deployment must not reuse a cached script, stylesheet or picture from an older UI."""
    return _LINKED_RE.sub(lambda m: f"{m[1]}/assets/{m[2]}?v={_asset_version(m[2])}", body)


def _brand_url() -> str:
    d = (get_settings().domain or "").strip().lower().rstrip("/")
    host = (urlsplit(f"//{d}").hostname or "") if d else ""
    if host == "mayinsa.com" or host.endswith(".mayinsa.com"):
        return "https://mayinsa.com"
    return "/"


def page(name: str, **values) -> HTMLResponse:
    body = (ASSETS / name).read_text(encoding="utf-8")
    # the product's name comes from names.py, never the page's text
    values = {
        "product": names.DISPLAY_NAME, "app": names.APP,
        "initial": names.DISPLAY_NAME[:1],
        "brand_url": _brand_url(),
        "notice": "", "resend_hidden": "hidden", "forgot_hidden": "",
        "forgot_aux_hidden": "hidden", "email_val": "", "pw_attrs": "",
        "pw_hint": "", "pw_hint_hidden": "hidden", "pw_autofocus": "",
        "email_autofocus": "", "subtitle_email": "", "subtitle_email_hidden": "hidden",
        "subtitle_after": "", "form_action": "/login", "page_title": "Sign in", "art": "letter",
        **values,
    }
    if values.get("switch_text") == "":
        body = body.replace('  <p class="switch"><a href="{{switch_url}}">{{switch_text}}</a></p>\n', "")
    body = _TOKEN_RE.sub(
        lambda m: html.escape(str(values[m.group(1)]), quote=True) if m.group(1) in values else m.group(0),
        body,
    )
    return HTMLResponse(with_versions(body), headers=BROWSER_HEADERS)
