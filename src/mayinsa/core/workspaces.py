"""Workspaces: who owns the data a person works in, and how many apps may connect to it.

Server-only (Postgres). Every account has a workspace of its own, opened by the
database with the account. A request acts as a person in one workspace; this module is
where a credential's person becomes that pair.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Any
from uuid import UUID

from .. import extensions, extras, identity
from ..config import get_settings
from ..db import system_cursor, system_tx
from ..identity import Caller, acting_as
from ..names import LOCAL_ACTOR
from ..store import get_store
from . import app_names, clock, limits, refs, taxonomy
from .errors import InvalidInput, NotFound

if TYPE_CHECKING:
    import psycopg

# Transaction-scoped advisory lock (next to the other numbers in this family): one app
# connects to a workspace at a time, so two at once can't both take the last place.
_APPS_LOCK_KEY = 8237653
# Whatever a plan allows, one workspace never holds more, and no more keys and sign-ins of them.
_MAX_APPS = 500

# A connection made by signing in (ChatGPT, Claude) that can still act: it can renew
# itself, or its app is being connected right now. One that lapsed holds no place.
_LIVE_CONNECTION = """
    (a.created_at > now() - interval '10 minutes' OR EXISTS (
        SELECT 1 FROM fg_oauth_state s
        WHERE s.kind IN ('refresh', 'code') AND s.data->>'sub' = a.user_id::text
          AND s.data->>'client_id' = a.client_id AND s.expires_at > now()))
"""


def personal_id(user_id: str) -> str | None:
    """The account's own workspace."""
    with system_cursor() as cur:
        cur.execute("SELECT id::text AS id FROM fg_workspaces WHERE personal_of = %s",
                    (str(UUID(user_id)),))
        row = cur.fetchone()
    return row["id"] if row else None


def caller(user_id: str, *, actor: str | None = None, client: str | None = None,
           agent: str | None = None) -> Caller:
    """The account acting in its own workspace."""
    workspace = personal_id(user_id)
    if workspace is None:
        raise NotFound("this account no longer exists")
    return Caller(actor=actor, user_id=user_id, workspace_id=workspace, client=client,
                  agent=agent)


def operating(me: Caller | None) -> Caller | None:
    """Whoever types a command on the server, or runs a local client on its database, acts
    in the operator's own workspace. Without this they would see every account at once, and
    a name several accounts use, such as ``global``, would be anybody's."""
    if me is None or me.actor != LOCAL_ACTOR or get_settings().uses_sqlite:
        return me
    with system_cursor() as cur:
        cur.execute("SELECT EXISTS (SELECT 1 FROM fg_workspaces WHERE personal_of IS NOT NULL) AS any")
        if not cur.fetchone()["any"]:
            return me
    extras.need("bcrypt", extras.SERVER, "a database with accounts")
    from . import accounts

    own = caller(accounts.operator_id())
    return replace(me, user_id=own.user_id, workspace_id=own.workspace_id)


def run_operating(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    with acting_as(operating(identity.current())):
        return fn(*args, **kwargs)


def provision_workspace(user_id: str) -> dict:
    """Idempotently ensure the account's own ``global`` project exists."""
    with acting_as(caller(user_id, actor=f"user:{user_id}")), get_store().write() as tx:
        return taxonomy.ensure_project_row(tx, refs.GLOBAL_SLUG)


def servers_own(cur: psycopg.Cursor) -> str:
    """The workspace of a server without accounts."""
    cur.execute("SELECT fg_servers_own_workspace()::text AS id")
    return cur.fetchone()["id"]


def app_limit(cur: psycopg.Cursor, workspace_id: str, of_an_account: bool = True) -> int:
    most = limits.of(workspace_id, cur).apps if of_an_account else 0
    return min(_MAX_APPS, most) if most > 0 else _MAX_APPS


def connections(cur: psycopg.Cursor, workspace_id: str) -> list[dict]:
    """Each key and each sign-in of an app that can act here now. What signed in as something
    else (``extensions.Connection``) is no app."""
    cur.execute(
        "SELECT agent AS name, NULL AS client_id FROM fg_agent_keys "
        "WHERE workspace_id = %(ws)s AND revoked_at IS NULL "
        "UNION ALL SELECT c.data->>'client_name', a.client_id FROM fg_oauth_approvals a "
        "LEFT JOIN fg_oauth_state c ON c.kind = 'client' "
        "  AND c.key = encode(sha256(convert_to(a.client_id, 'UTF8')), 'hex') "
        f"WHERE a.workspace_id = %(ws)s AND {_LIVE_CONNECTION} "
        "AND coalesce(c.data->>'scope', '') <> ALL(%(no_apps)s)",
        {"ws": workspace_id,
         "no_apps": [kind.scope for each in extensions.installed() for kind in each.connections]})
    return list(cur.fetchall())


def _apps(cur: psycopg.Cursor, workspace_id: str) -> list[str]:
    """The app behind each of them. One that signed in without a name is an app of its own."""
    return [app_names.app_of(row["name"]) or f"?{row['client_id']}"
            for row in connections(cur, workspace_id)]


def connected_apps(cur: psycopg.Cursor, workspace_id: str) -> int:
    """How many apps can act in this workspace now. One on two computers, or connected again
    after its sign-in was lost, is still one."""
    return len(set(_apps(cur, workspace_id)))


def is_connected(cur: psycopg.Cursor, user_id: str, client_id: str) -> bool:
    """Whether this signed-in app holds a place already."""
    cur.execute("SELECT 1 FROM fg_oauth_approvals a WHERE a.user_id = %s AND a.client_id = %s "
                f"AND {_LIVE_CONNECTION}", (user_id, client_id))
    return cur.fetchone() is not None


def lock_apps(cur: psycopg.Cursor, workspace_id: str) -> None:
    cur.execute("SELECT pg_advisory_xact_lock(%s, hashtext(%s))", (_APPS_LOCK_KEY, workspace_id))


def require_room_for_an_app(cur: psycopg.Cursor, workspace_id: str, of_an_account: bool = True,
                            *, name: str | None = None) -> None:
    """Refuse one app too many; one that is here already always has room. The lock is held until
    the caller's transaction ends."""
    lock_apps(cur, workspace_id)
    limit = app_limit(cur, workspace_id, of_an_account)
    there = _apps(cur, workspace_id)
    if len(there) >= _MAX_APPS or (len(set(there)) >= limit and app_names.app_of(name) not in there):
        raise InvalidInput(f"{limit} apps are connected, the most allowed here; "
                           "disconnect one you no longer use first")


def require_room_for(cur: psycopg.Cursor, workspace_id: str, kind: extensions.Connection) -> None:
    """The same for what is no app and takes none's place."""
    cur.execute("SELECT count(*) AS n FROM fg_oauth_approvals a JOIN fg_oauth_state c "
                "ON c.kind = 'client' AND c.key = encode(sha256(convert_to(a.client_id, 'UTF8')), 'hex') "
                f"WHERE a.workspace_id = %s AND {_LIVE_CONNECTION} AND c.data->>'scope' = %s",
                (workspace_id, kind.scope))
    if cur.fetchone()["n"] >= kind.most:
        raise InvalidInput(f"{kind.most} {kind.called} are connected, the most allowed; "
                           "disconnect one you no longer use first")


def time_zone(workspace_id: str) -> str | None:
    """The clock its dates are meant on; None until somebody chose one."""
    with system_cursor() as cur:
        cur.execute("SELECT time_zone FROM fg_workspaces WHERE id = %s", (workspace_id,))
        return cur.fetchone()["time_zone"]


def set_time_zone(workspace_id: str, name: str) -> None:
    """From now on. A date that was chosen already stays on the clock it was chosen on."""
    clock.zone(name)
    with system_tx() as cur:
        cur.execute("UPDATE fg_workspaces SET time_zone = %s WHERE id = %s", (name, workspace_id))


def usage(workspace_id: str) -> dict[str, int]:
    with system_cursor() as cur:
        return {"apps": connected_apps(cur, workspace_id), "apps_limit": app_limit(cur, workspace_id)}
