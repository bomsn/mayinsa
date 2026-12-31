"""Durable OAuth state. Atomic consumption prevents replay across server workers."""

from __future__ import annotations

import hashlib
import time

from psycopg.types.json import Jsonb

from .. import extensions
from ..db import system_cursor, system_tx
from . import workspaces
from .errors import NotFound


def _key(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class Store:
    def __init__(self, kind: str, ttl: int | None = None):
        self.kind, self.ttl = kind, ttl

    def get(self, key: str, default=None):
        with system_cursor() as cur:
            cur.execute("SELECT data FROM fg_oauth_state WHERE kind=%s AND key=%s "
                        "AND (expires_at IS NULL OR expires_at > now())", (self.kind, _key(key)))
            row = cur.fetchone()
        return row["data"] if row else default

    def __setitem__(self, key: str, value: dict):
        expiry = value.get("exp") or (time.time() + self.ttl if self.ttl else None)
        with system_tx() as cur:
            cur.execute("INSERT INTO fg_oauth_state (kind,key,data,expires_at) "
                        "VALUES (%s,%s,%s,to_timestamp(%s)) "
                        "ON CONFLICT (kind,key) DO UPDATE SET data=EXCLUDED.data, "
                        "expires_at=EXCLUDED.expires_at",
                        (self.kind, _key(key), Jsonb(value), expiry))

    def pop(self, key: str, default=None):
        with system_tx() as cur:
            cur.execute("DELETE FROM fg_oauth_state WHERE kind=%s AND key=%s RETURNING "
                        "data, (expires_at IS NULL OR expires_at > now()) AS valid",
                        (self.kind, _key(key)))
            row = cur.fetchone()
        return row["data"] if row and row["valid"] else default

    def __len__(self):
        with system_cursor() as cur:
            cur.execute("SELECT count(*) AS n FROM fg_oauth_state WHERE kind=%s", (self.kind,))
            return cur.fetchone()["n"]

    def evict_oldest(self) -> int:
        with system_tx() as cur:
            cur.execute("SELECT count(*) AS n FROM fg_oauth_state WHERE kind=%s", (self.kind,))
            batch = max(1, int(cur.fetchone()["n"]) // 10)
            if self.kind == "client":
                # First prune stale unapproved registrations (>7d); if none qualify (e.g. a
                # burst flood), prune oldest UNAPPROVED registrations, never live approved ones.
                cur.execute(
                    "DELETE FROM fg_oauth_state WHERE kind='client' AND key IN ("
                    "  SELECT c.key FROM fg_oauth_state c "
                    "  WHERE c.kind = 'client' "
                    "    AND c.created_at < now() - interval '7 days' "
                    "    AND NOT EXISTS ("
                    "      SELECT 1 FROM fg_oauth_approvals a "
                    "      WHERE encode(sha256(convert_to(a.client_id, 'UTF8')), 'hex') = c.key"
                    "    ) "
                    "  ORDER BY c.created_at LIMIT %s"
                    ")",
                    (batch,),
                )
                if cur.rowcount > 0:
                    return int(cur.rowcount)
                cur.execute(
                    "DELETE FROM fg_oauth_state WHERE kind='client' AND key IN ("
                    "  SELECT c.key FROM fg_oauth_state c "
                    "  WHERE c.kind = 'client' "
                    "    AND NOT EXISTS ("
                    "      SELECT 1 FROM fg_oauth_approvals a "
                    "      WHERE encode(sha256(convert_to(a.client_id, 'UTF8')), 'hex') = c.key"
                    "    ) "
                    "  ORDER BY c.created_at LIMIT %s"
                    ")",
                    (batch,),
                )
                return int(cur.rowcount or 0)
            cur.execute("DELETE FROM fg_oauth_state WHERE kind=%s AND key IN "
                        "(SELECT key FROM fg_oauth_state WHERE kind=%s "
                        "ORDER BY created_at LIMIT %s)",
                        (self.kind, self.kind, batch))
            return int(cur.rowcount or 0)


def sweep():
    with system_tx() as cur:
        cur.execute("DELETE FROM fg_oauth_state WHERE expires_at < now()")


def approve(user_id: str, client_id: str) -> None:
    """Connect an app to the person's own workspace, or refuse one app too many. One that
    is connected already keeps its place; one that lapsed takes a new one."""
    workspace_id = workspaces.personal_id(user_id)
    if workspace_id is None:
        raise NotFound("this account no longer exists")
    client = Store("client").get(client_id) or {}
    with system_tx() as cur:
        workspaces.lock_apps(cur, workspace_id)
        if workspaces.is_connected(cur, user_id, client_id):
            return
        kind = extensions.connection(client.get("scope"))
        if kind:
            workspaces.require_room_for(cur, workspace_id, kind)
        else:
            workspaces.require_room_for_an_app(cur, workspace_id, name=client.get("client_name"))
        cur.execute("INSERT INTO fg_oauth_approvals(user_id,client_id,workspace_id) "
                    "VALUES (%s,%s,%s) ON CONFLICT (user_id,client_id) "
                    "DO UPDATE SET created_at = now()", (user_id, client_id, workspace_id))


def approved(user_id: str, client_id: str) -> str | None:
    """The workspace this person connected the app to, or None when they did not, or no
    longer belong to it."""
    with system_cursor() as cur:
        cur.execute("SELECT a.workspace_id::text AS id FROM fg_oauth_approvals a "
                    "JOIN fg_workspace_members m "
                    "  ON m.workspace_id = a.workspace_id AND m.user_id = a.user_id "
                    "WHERE a.user_id=%s AND a.client_id=%s", (user_id, client_id))
        row = cur.fetchone()
    return row["id"] if row else None


# An app somebody connected stays connected. Only one that was away this long signs in again.
UNUSED_DAYS = 180
# How long a spent code or renewal token is remembered.
_USED_TTL = "7 days"
# How long after its use the same one again is no sign of a thief. A code: an app repeating a
# request whose answer it never got. A renewal token: that, or a second window of the app, which
# has been holding the one they both started with. It gets a successor of its own, so many times.
_CODE_GRACE, _RENEWAL_GRACE = "60 seconds", "24 hours"
_MOST_REPEATS = 20


def _remember_used(cur, token: str, data: dict, *, renews: bool = False) -> None:
    kept = {k: data[k] for k in ("sub", "client_id", *(("sv", "scope") if renews else ())) if k in data}
    cur.execute("INSERT INTO fg_oauth_state(kind,key,data,expires_at) "
                f"VALUES ('used',%s,%s,now() + interval '{_USED_TTL}') ON CONFLICT DO NOTHING",
                (_key(token), Jsonb(kept | {"renews": renews})))


def renew_again(token: str, client_id: str) -> dict | None:
    """What a renewal token stood for that was spent a moment ago, for one more successor."""
    with system_tx() as cur:
        cur.execute("UPDATE fg_oauth_state SET data = jsonb_set(data, '{again}', "
                    "  to_jsonb(coalesce((data->>'again')::int, 0) + 1)) "
                    "WHERE kind='used' AND key=%s AND data->>'renews' = 'true' "
                    "AND data->>'client_id' = %s AND coalesce((data->>'again')::int, 0) < %s "
                    f"AND created_at > now() - interval '{_RENEWAL_GRACE}' RETURNING data",
                    (_key(token), client_id, _MOST_REPEATS))
        row = cur.fetchone()
    return row["data"] if row else None


def use_code(code: str) -> dict | None:
    """Spend a sign-in code: its data once, then never again."""
    with system_tx() as cur:
        cur.execute("DELETE FROM fg_oauth_state WHERE kind='code' AND key=%s "
                    "RETURNING data, expires_at > now() AS valid", (_key(code),))
        row = cur.fetchone()
        if not row or not row["valid"]:
            return None
        _remember_used(cur, code, row["data"])
        return row["data"]


def end_if_stolen(token: str) -> tuple[str, str] | None:
    """End the connection when a code or renewal token comes back long after it was spent:
    two parties hold it, and nothing says which of them is the app the person connected. The
    answer: whose it was, and which app's."""
    with system_cursor() as cur:
        cur.execute("SELECT data FROM fg_oauth_state WHERE kind='used' AND key=%s "
                    "AND expires_at > now() AND created_at < now() - CASE WHEN data->>'renews' = 'true' "
                    f"THEN interval '{_RENEWAL_GRACE}' ELSE interval '{_CODE_GRACE}' END",
                    (_key(token),))
        row = cur.fetchone()
    if row is None:
        return None
    revoke_connection(row["data"]["sub"], row["data"]["client_id"])
    return row["data"]["sub"], row["data"]["client_id"]


def rotate_refresh(token: str, client_id: str, replacement: str) -> dict | None:
    """Consume and replace in one transaction, so an interrupted renewal can roll back."""
    with system_tx() as cur:
        cur.execute("SELECT data FROM fg_oauth_state WHERE kind='refresh' AND key=%s "
                    "AND expires_at > now()", (_key(token),))
        row = cur.fetchone()
        if not row or row["data"]["client_id"] != client_id:
            return None
        # Lock consent before the token, matching revoke's lock order. A concurrent
        # revocation must also delete a replacement issued by an in-flight renewal.
        cur.execute("SELECT 1 FROM fg_oauth_approvals WHERE user_id=%s AND client_id=%s "
                    "FOR KEY SHARE", (row["data"]["sub"], client_id))
        if not cur.fetchone():
            return None
        cur.execute("SELECT data FROM fg_oauth_state WHERE kind='refresh' AND key=%s "
                    "AND expires_at > now() FOR UPDATE", (_key(token),))
        row = cur.fetchone()
        if not row:
            return None
        data = row["data"]
        # A sliding inactivity window keeps an actively used connector connected.
        data["exp"] = time.time() + UNUSED_DAYS * 24 * 3600
        cur.execute("DELETE FROM fg_oauth_state WHERE kind='refresh' AND key=%s", (_key(token),))
        _remember_used(cur, token, data, renews=True)
        cur.execute("INSERT INTO fg_oauth_state(kind,key,data,expires_at) "
                    "VALUES ('refresh',%s,%s,to_timestamp(%s))",
                    (_key(replacement), Jsonb(data), data["exp"]))
        return data


def list_connections(user_id: str) -> list[dict]:
    with system_cursor() as cur:
        cur.execute(
            "SELECT a.client_id, a.created_at, "
            "coalesce(max(r.expires_at) > now(), false) AS renewable, "
            "max(r.expires_at) AS renewal_expires_at, max(r.created_at) AS renewed_at "
            "FROM fg_oauth_approvals a LEFT JOIN fg_oauth_state r "
            "ON r.kind='refresh' AND r.data->>'sub'=a.user_id::text "
            "AND r.data->>'client_id'=a.client_id "
            "WHERE a.user_id=%s GROUP BY a.user_id, a.client_id, a.created_at "
            "ORDER BY a.created_at DESC",
            (user_id,),
        )
        result = []
        for row in cur.fetchall():
            cur.execute(
                "SELECT data FROM fg_oauth_state WHERE kind='client' AND key=%s",
                (_key(row["client_id"]),),
            )
            client = cur.fetchone()
            result.append({
                **row,
                "name": (client["data"].get("client_name") if client else None) or "Memory connector",
            })
        return result


def revoke_connection(user_id: str, client_id: str) -> dict:
    with system_tx() as cur:
        cur.execute(
            "DELETE FROM fg_oauth_approvals WHERE user_id=%s AND client_id=%s",
            (user_id, client_id),
        )
        cur.execute(
            "DELETE FROM fg_oauth_state WHERE kind IN ('refresh', 'code', 'used') "
            "AND data->>'sub'=%s AND data->>'client_id'=%s",
            (user_id, client_id),
        )
    return {"revoked": True}
