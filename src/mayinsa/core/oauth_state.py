"""Durable OAuth state. Atomic consumption prevents replay across server workers."""

from __future__ import annotations

import hashlib
import secrets
import time

from psycopg.types.json import Jsonb

from ..db import system_cursor, system_tx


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


def approve(user_id: str, client_id: str):
    with system_tx() as cur:
        cur.execute("INSERT INTO fg_oauth_approvals(user_id,client_id) VALUES (%s,%s) "
                    "ON CONFLICT DO NOTHING", (user_id, client_id))


def approved(user_id: str, client_id: str) -> bool:
    with system_cursor() as cur:
        cur.execute("SELECT 1 FROM fg_oauth_approvals WHERE user_id=%s AND client_id=%s",
                    (user_id, client_id))
        return cur.fetchone() is not None


def rotate_refresh(token: str, client_id: str) -> tuple[str, dict] | None:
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
        replacement = secrets.token_urlsafe(32)
        # A sliding inactivity window keeps an actively used connector connected.
        data["exp"] = time.time() + 30 * 24 * 3600
        cur.execute("DELETE FROM fg_oauth_state WHERE kind='refresh' AND key=%s", (_key(token),))
        cur.execute("INSERT INTO fg_oauth_state(kind,key,data,expires_at) "
                    "VALUES ('refresh',%s,%s,to_timestamp(%s))",
                    (_key(replacement), Jsonb(data), data["exp"]))
        return replacement, data


def list_connections(user_id: str) -> list[dict]:
    with system_cursor() as cur:
        cur.execute(
            "SELECT a.client_id, a.created_at, "
            "coalesce(max(r.expires_at) > now(), false) AS renewable, "
            "max(r.expires_at) AS renewal_expires_at "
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
            "DELETE FROM fg_oauth_state WHERE kind IN ('refresh', 'code') "
            "AND data->>'sub'=%s AND data->>'client_id'=%s",
            (user_id, client_id),
        )
    return {"revoked": True}
