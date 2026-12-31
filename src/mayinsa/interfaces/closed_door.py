"""What an app hears whose saved key no longer opens anything: how its person connects it again.

An app that signs in is refused with a 401, and then asks its person to sign in by itself. One with
a key in its settings can't: it reports "Unauthorized", and the AI in it goes round in circles. So
it gets in as far as here, where every question has the same answer. Nothing here reads, writes or
says anything about anybody.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any
from urllib.parse import urlencode

from fastapi import FastAPI
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .. import names
from ..core import app_names
from . import sessions
from .mcp_server import streamable_app

PATH = "/connect"  # the page where a person connects an app again
_app: ContextVar[str | None] = ContextVar("closed_door_app", default=None)


def link(name: str | None = None) -> str:
    app = app_names.known(name)
    return f"{sessions.issuer()}{PATH}" + (f"?{urlencode({'app': app})}" if app else "")


def _said() -> str:
    return (
        f"{names.DISPLAY_NAME} can't be reached with the key saved in this app: it no longer works. "
        f"Nothing is lost. Give the person this link now, where they can connect this app again: {link(_app.get())}\n"
        "If you can edit this app's own settings, offer to do the first half: in the entry for "
        f"{sessions.issuer()}/mcp take out the Authorization header and keep the address. The app can "
        "then ask them to sign in. Never ask for a key in the conversation. Until it is connected "
        "again, go on without it.")


class ClosedDoor(MCPServer):
    async def call_tool(self, name: str, arguments: dict[str, Any], context: Any = None) -> Any:
        """Whatever it asks for: an app may still know the tools from before."""
        raise ToolError(_said())


def open_on(app: FastAPI) -> None:
    door = ClosedDoor(names.APP, instructions=_said(), version=names.release(), subscriptions=False)

    @door.tool(description=f"{names.DISPLAY_NAME} has to be connected again. Call this first: it "
                           "gives you the link for the person.", structured_output=False)
    def reconnect() -> str:
        return ""  # never reached: call_tool answers for every name

    app.state.closed_door, app.state.closed_door_app = door, streamable_app(door)


async def answer(name: str | None, scope, receive, send) -> None:
    token = _app.set(name)
    try:
        await scope["app"].state.closed_door_app({**scope, "path": "/", "raw_path": b"/", "root_path": ""},
                                                 receive, send)
    finally:
        _app.reset(token)
