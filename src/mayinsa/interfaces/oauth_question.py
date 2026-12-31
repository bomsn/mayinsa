"""What an app asks somebody to say yes to, from the moment it sends them here until they do.

It stays with the browser it was asked in, for half an hour, and it is answered once: somebody
new makes an account first, with a code from their inbox, and still has to find it here.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time

from fastapi import Request
from fastapi.responses import Response

from .. import names
from ..core import oauth_state
from ..identity import same_secret
from . import sessions

_LASTS = 30 * 60
_MOST = 5000
_asked = oauth_state.Store("pending", ttl=_LASTS)
# Ties a connection being made to the browser it began in, so that a link to somebody else's
# half-made one can't be finished with the account of whoever opens it.
_BROWSER_COOKIE = f"{names.APP}_connecting"
_PARTS = ("browser", "client_id", "redirect_uri", "state", "code_challenge", "scope", "resource")


def ask(request: Request, **question: str | None) -> tuple[str, dict]:
    """The number its page carries, and the question as it is kept."""
    if len(_asked) >= _MOST:
        _asked.evict_oldest()
    browser = request.cookies.get(_BROWSER_COOKIE) or secrets.token_urlsafe(24)
    kept = {"browser": browser, **question, "ts": time.time()}
    rid = secrets.token_urlsafe(16) + _fingerprint(kept)
    _asked[rid] = kept
    return rid, kept


def stay(page: Response, question: dict) -> None:
    """With the browser that is shown this page."""
    sessions.set_cookie(page, _BROWSER_COOKIE, question["browser"], _LASTS)


def _fingerprint(question: dict) -> str:
    """Of all of it. The page carries it, so a yes is only ever to the app and the address that
    page showed, whatever became of the row in the database since."""
    said = json.dumps([question.get(part) for part in _PARTS])
    whole = hashlib.sha256(said.encode("utf-8", "surrogatepass")).digest()
    return base64.urlsafe_b64encode(whole).rstrip(b"=").decode()


def still_open(request: Request, rid: str) -> dict | None:
    """The question, if it is still fresh, unchanged, and was asked in this browser."""
    question = _asked.get(rid) if rid else None
    if not question or not rid.endswith(_fingerprint(question)):
        return None
    here = request.cookies.get(_BROWSER_COOKIE) or ""
    if not same_secret(question.get("browser") or "", here):
        return None
    return question if time.time() - question["ts"] <= _LASTS else None


def answer(rid: str) -> bool:
    """True once. Two yeses at the same moment are one."""
    return bool(_asked.pop(rid, None))
