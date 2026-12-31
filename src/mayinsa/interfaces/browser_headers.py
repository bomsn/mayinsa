"""What an answer gets on its way out. A page for a browser: private headers, and a limit on
how often one person or address may ask. Every answer to an app: that no cache may keep it."""

from __future__ import annotations

import asyncio

from starlette.datastructures import MutableHeaders
from starlette.requests import HTTPConnection

from ..ratelimit import allow_ip, allow_person
from . import entrance, notices, sessions


_TO_APPS = ("/v1/", "/mcp")


def kept_by_nobody(scope, send):
    """What an app is answered is somebody's memory."""
    if not scope.get("path", "").startswith(_TO_APPS):
        return send

    async def told(message):
        if message["type"] == "http.response.start":
            MutableHeaders(scope=message).setdefault("Cache-Control", "no-store")
        await send(message)
    return told


async def _may_ask(scope) -> bool:
    """A sign-in we issued, which nobody can make up, counts for its person, before anything is
    looked up. Everybody else counts for their address: the one a trusted proxy named
    (--forwarded-allow-ips), never a header a caller could make up."""
    person = sessions.session_user_id(HTTPConnection(scope).cookies.get(sessions.SESSION_COOKIE))
    if person:
        return await asyncio.to_thread(allow_person, person)
    return await asyncio.to_thread(allow_ip, (scope.get("client") or ("unknown", 0))[0])


class BrowserHeadersMiddleware:
    """Keeps private pages out of caches and frames, without holding back the memory's own
    streams. A page that needs a policy of its own sets it, and keeps it."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        ours = path in notices.BROWSER_PATHS or path.startswith(("/app/", *entrance.now().paths))
        if scope["type"] != "http" or not ours:
            return await self.app(scope, receive, send)
        # The sign-in pages are counted by BearerAuthMiddleware.
        if path in ("/", "/app") or path.startswith("/app/"):
            if not await _may_ask(scope):
                return await notices.answer(notices.TOO_MANY, scope)(scope, receive, send)

        async def private_send(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in notices.BROWSER_HEADERS.items():
                    headers.setdefault(name, value)
            await send(message)
        await self.app(scope, receive, private_send)
