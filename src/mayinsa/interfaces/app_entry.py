"""An app at the door: who it is, and whether it can read anything here at all.

One that is known and opens nothing is refused like a stranger. That is what makes an app that
signs in ask its person to do so again. One with a key in its settings can't ask: over MCP it is
answered at the closed door instead (closed_door.py), with a link for its person.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import MutableMapping
from dataclasses import dataclass
from typing import Any

from .. import extensions, names
from ..config import get_settings
from ..core import agent_keys, app_names, workspaces
from ..identity import Caller
from . import closed_door, entrance, notices, oauth, turns


@dataclass(frozen=True)
class DeadKey:
    """A key that was good once. ``name``: of the app that has it, if anybody knows."""
    name: str | None


def _brought(presented: str) -> str:
    return presented[7:] if presented.startswith("Bearer ") else ""


def connection(presented: str) -> str | None:
    """Whose app this is by a sign-in we issued; None: not known before it is looked up."""
    token = _brought(presented)
    return oauth.connection_of(token) if token else None


def admitted(token: str, user_agent: str | None) -> Caller | DeadKey | None:
    """None: refused. An app that was connected once is noted for its person (entrance.py)."""
    me = oauth.bearer_caller(token)
    if me is None:
        return _once_connected(token, user_agent)
    if me.workspace_id is None or entrance.now().opens_for(me.workspace_id, me.held):
        return me
    # What a program calls itself in passing is a name only when it is an app we know.
    passing = user_agent if app_names.known(user_agent) else None
    entrance.now().turned_away(me.workspace_id, me.agent or me.client or passing, by_choice=False)
    return None if oauth.verify_jwt(token) else DeadKey(me.agent or passing)


def _once_connected(token: str, user_agent: str | None) -> DeadKey | None:
    """Its person ended the connection, or signed out everywhere, and the app still tries."""
    settings = get_settings()
    if settings.uses_sqlite:
        return None
    ended = agent_keys.whose_was(token)
    if ended:
        entrance.now().turned_away(*ended, by_choice=True)
        return DeadKey(ended[1] if app_names.known(ended[1]) else user_agent)
    claims = (oauth.verify_jwt(token) if settings.oauth_active else None) or {}
    workspace_id = workspaces.personal_id(claims["sub"]) if claims.get("client_id") else None
    if workspace_id:
        entrance.now().turned_away(workspace_id, claims.get("client_name"), by_choice=True)
    return None


async def refuse(send, *, had_one: bool) -> None:
    """``had_one``: it brought a key or a sign-in that no longer counts."""
    settings = get_settings()
    challenge, body = "Bearer", {"detail": "missing or invalid bearer token"}
    if settings.oauth_active:
        challenge = oauth.www_authenticate(ended=had_one)
        if had_one:
            said = (f"This connection to {names.DISPLAY_NAME} has ended. To connect it again, open "
                    f"{closed_door.link()}")
            body = {"error": "invalid_token", "error_description": said, "detail": said}
    payload = json.dumps(body).encode()
    start: MutableMapping[str, Any] = {
        "type": "http.response.start", "status": 401,
        "headers": [(b"content-type", b"application/json"),
                    (b"content-length", str(len(payload)).encode()),
                    (b"www-authenticate", challenge.encode())]}
    await send(start)
    await send({"type": "http.response.body", "body": payload})


async def enter(presented: str, user_agent: str | None, scope, receive, send,
                ) -> tuple[Caller, str] | None:
    """The caller and what it brought, or None once it has been refused. In a thread: every
    answer comes from the database."""
    token = _brought(presented)
    me = await asyncio.to_thread(admitted, token, user_agent) if token else None
    if isinstance(me, DeadKey):
        if scope.get("path", "").startswith("/mcp"):
            await closed_door.answer(me.name, scope, receive, send)
            return None
        me = None
    if me is None:
        await refuse(send, had_one=bool(token))
        return None
    if not _belongs_at(scope.get("path", ""), me):
        await notices.answer(notices.NOT_FOR_YOU, scope)(scope, receive, send)
        return None
    return me, token


def _belongs_at(path: str, me: Caller) -> bool:
    """One that is no app reaches its own addresses and nothing else, and no app reaches those."""
    its_kind = extensions.connection(me.scope)
    if its_kind:
        return path.startswith(its_kind.path)
    return not any(path.startswith(kind.path) for each in extensions.installed()
                   for kind in each.connections)


async def heard_from() -> None:
    """The caller was heard from, which an extension may go by."""
    for each in extensions.installed():
        await turns.in_thread(each.heard_from)
