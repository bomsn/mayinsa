"""Hosted per-agent API keys: SHA-256 hashed credentials over fg_agent_keys.

Server-only (Postgres). Each key authenticates one named agent handle with optional
default project and default area, setting the server-side Caller so an
agent cannot spoof or drift its handle across sessions.

A key belongs to a workspace and to the person who made it (``owner_user_id``): it works
while that person is a member there, and row security scopes reading and revoking. A key
of nobody works only on a server without accounts.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
from uuid import UUID

from .. import identity, names
from ..db import cursor, system_cursor, system_tx, tenant, tx
from ..store import get_store
from . import faults, hygiene, refs, slugs, workspaces
from .errors import InvalidInput, NotFound

logger = logging.getLogger(names.APP)

# Distinct prefix so secret scanners, hygiene lint, and BearerAuthMiddleware recognize
# Mayinsa agent keys before touching Postgres.
KEY_PREFIX = f"{names.APP}_ak_"
_KEY_SECRET_BYTES = 32  # 256 bits -> 43 urlsafe base64 chars
_MIN_KEY_LEN = len(KEY_PREFIX) + 32
_MAX_NICHE_PATH_CHARS = 256
_MAX_NICHE_DEPTH = 8


def is_agent_key(token: str) -> bool:
    """Fast prefix gate so static tokens, OAuth JWTs, and random garbage never query
    fg_agent_keys."""
    return isinstance(token, str) and token.startswith(KEY_PREFIX) and len(token) >= _MIN_KEY_LEN


def _digest(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _prefix(raw: str) -> str:
    """Safe display hint exposing 4 leading + 4 trailing chars (leaves 208 bits secret)."""
    body = raw[len(KEY_PREFIX):]
    return f"{KEY_PREFIX}{body[:4]}...{body[-4:]}"


def _key_uuid(value: str) -> str:
    try:
        return str(UUID(value))
    except (ValueError, TypeError) as e:
        raise InvalidInput("invalid agent key ID") from e


def create_key(
    agent: str,
    *,
    default_project: str | None = None,
    default_niche: str | None = None,
    actor: str | None = None,
) -> dict:
    """Mint a per-agent key, store only its SHA-256 hash, audit creation, and return the
    row with the plaintext ``key`` once (never retrievable again)."""
    agent_slug = slugs.slugify_agent(agent)
    proj_raw = hygiene.given(default_project)
    niche_raw = hygiene.given(default_niche)

    proj_slug: str | None = None
    if proj_raw is not None:
        proj_slug = slugs.slugify(proj_raw)

    niche_path: str | None = None
    if niche_raw is not None:
        if niche_raw.strip() == slugs.PROJECT_WIDE:
            raise InvalidInput(
                "'/' is the whole project; leave the default area empty for that"
            )
        niche_path = slugs.validate_niche_path(niche_raw)
        if len(niche_path) > _MAX_NICHE_PATH_CHARS or niche_path.count("/") + 1 > _MAX_NICHE_DEPTH:
            raise InvalidInput(
                f"the default area must be at most {_MAX_NICHE_PATH_CHARS} chars and "
                f"{_MAX_NICHE_DEPTH} levels deep"
            )
        if proj_slug == refs.GLOBAL_SLUG:
            raise InvalidInput(
                "the global project has no areas; leave the default area empty"
            )

    who = tenant()
    raw = KEY_PREFIX + secrets.token_urlsafe(_KEY_SECRET_BYTES)
    digest = _digest(raw)
    prefix = _prefix(raw)

    if proj_slug is not None:
        with get_store().read() as reads:
            project = reads.project(proj_slug)
        if project is None or project["archived_at"] is not None:
            raise NotFound(f"project {proj_slug!r} does not exist")

    # Not the caller's own scope: the limit counts signed-in connections too, which that
    # scope can't read. The workspace and the person come from the credential.
    with system_tx() as cur:
        workspace_id = who.workspace_id if who else workspaces.servers_own(cur)
        workspaces.require_room_for_an_app(cur, workspace_id, who is not None, name=agent_slug)
        cur.execute(
            """
            INSERT INTO fg_agent_keys
                (workspace_id, owner_user_id, agent, key_hash, key_prefix, default_project,
                 default_niche, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id::text AS id, agent, key_prefix, default_project, default_niche,
                      created_by, created_at, last_seen_at, revoked_at
            """,
            (workspace_id, who.user_id if who else None, agent_slug,
             digest, prefix, proj_slug, niche_path, actor),
        )
        row = cur.fetchone()
        detail = {
            "agent": agent_slug,
            "key_prefix": prefix,
        }  # not where it works: a project's name is somebody's own words, and a log stays
        cur.execute(
            "INSERT INTO fg_audit_log (memory_id, action, actor, detail) "
            "VALUES (%s, 'create_agent_key', %s, %s::jsonb)",
            (row["id"], actor, json.dumps(detail)),
        )

    return {**row, "key": raw}


def list_keys(*, include_revoked: bool = True) -> list[dict]:
    """Every hosted agent key (never the raw secret or its hash), active first."""
    where = "" if include_revoked else "WHERE revoked_at IS NULL "
    with cursor() as cur:
        cur.execute(
            "SELECT id::text AS id, agent, key_prefix, default_project, default_niche, "
            "       created_by, created_at, last_seen_at, revoked_at "
            f"FROM fg_agent_keys {where}"
            "ORDER BY (revoked_at IS NOT NULL), created_at DESC, id DESC"
        )
        return list(cur.fetchall())


def revoke_all(cur, user_id: str) -> None:
    """End every key of an account, in the caller's transaction (its password was reset)."""
    cur.execute(
        "WITH ended AS (UPDATE fg_agent_keys SET revoked_at = now() "
        "               WHERE owner_user_id = %s AND revoked_at IS NULL "
        "               RETURNING id, agent, key_prefix) "
        "INSERT INTO fg_audit_log (memory_id, action, actor, detail) "
        "SELECT id, 'revoke_agent_key', 'user:' || %s::text, "
        "       jsonb_build_object('agent', agent, 'key_prefix', key_prefix) FROM ended",
        (user_id, user_id))


def revoke_key(key_id: str, *, actor: str | None = None) -> dict:
    """Revoke an agent key immediately (audited, never deleted). Idempotent on an
    already-revoked key."""
    kid = _key_uuid(key_id)
    with tx() as cur:
        cur.execute(
            """
            UPDATE fg_agent_keys
               SET revoked_at = now()
             WHERE id = %s AND revoked_at IS NULL
            RETURNING id::text AS id, agent, key_prefix, default_project, default_niche,
                      created_by, created_at, last_seen_at, revoked_at
            """,
            (kid,),
        )
        row = cur.fetchone()
        if row is not None:
            detail = {"agent": row["agent"], "key_prefix": row["key_prefix"]}
            cur.execute(
                "INSERT INTO fg_audit_log (memory_id, action, actor, detail) "
                "VALUES (%s, 'revoke_agent_key', %s, %s::jsonb)",
                (row["id"], actor, json.dumps(detail)),
            )
            return {**row, "revoked": True}

        cur.execute(
            "SELECT id::text AS id, agent, key_prefix, default_project, default_niche, "
            "       created_by, created_at, last_seen_at, revoked_at "
            "FROM fg_agent_keys WHERE id = %s",
            (kid,),
        )
        existing = cur.fetchone()
        if existing is None:
            raise NotFound("agent key not found")
        return {**existing, "revoked": True}


def whose_was(token: str) -> tuple[str, str] | None:
    """The workspace and the name of a key that was ended. None: it is no key of ours."""
    if not is_agent_key(token):
        return None
    with system_cursor() as cur:
        cur.execute("SELECT workspace_id::text AS workspace_id, agent FROM fg_agent_keys "
                    "WHERE key_hash = %s AND revoked_at IS NOT NULL", (_digest(token),))
        row = cur.fetchone()
    return (row["workspace_id"], row["agent"]) if row else None


def _touch_last_seen(key_id: str) -> None:
    """Best-effort, throttled last_seen_at stamp: SKIP LOCKED + async commit so hot
    concurrent requests from one agent never wait on a row lock or WAL flush."""
    try:
        with system_tx() as cur:
            cur.execute("SET LOCAL synchronous_commit = off")
            cur.execute(
                """
                UPDATE fg_agent_keys k SET last_seen_at = now()
                FROM (SELECT id FROM fg_agent_keys
                      WHERE id = %s::uuid
                        AND revoked_at IS NULL
                        AND (last_seen_at IS NULL
                             OR last_seen_at < now() - interval '1 minute')
                      FOR NO KEY UPDATE SKIP LOCKED) due
                WHERE k.id = due.id
                """,
                (key_id,),
            )
    except Exception as e:  # noqa: BLE001 - bookkeeping must never break authentication
        faults.report(faults.Fault.KEY_SEEN, e)


def authenticate(token: str) -> identity.Caller | None:
    """Resolve a raw per-agent bearer key into a server-side Caller, or None when invalid,
    revoked, or made by somebody deactivated or no longer in its workspace. Always checks
    the live database."""
    if not is_agent_key(token):
        return None
    digest = _digest(token)
    with system_cursor() as cur:
        cur.execute(
            """
            SELECT k.id::text AS id, k.owner_user_id::text AS owner_user_id,
                   CASE WHEN m.user_id IS NOT NULL THEN k.workspace_id::text END AS workspace_id,
                   k.agent, k.key_hash, k.default_project, k.default_niche,
                   (k.last_seen_at IS NULL OR k.last_seen_at < now() - interval '1 minute') AS needs_touch
            FROM fg_agent_keys k
            LEFT JOIN fg_users u ON u.id = k.owner_user_id
            LEFT JOIN fg_workspace_members m
                   ON m.workspace_id = k.workspace_id AND m.user_id = k.owner_user_id
            WHERE k.key_hash = %s
              AND k.revoked_at IS NULL
              AND ((u.is_active = true AND m.user_id IS NOT NULL)
                   OR (k.owner_user_id IS NULL AND NOT EXISTS (SELECT 1 FROM fg_users)))
            """,
            (digest,),
        )
        row = cur.fetchone()
    if row is None or not hmac.compare_digest(row["key_hash"], digest):
        return None
    if row["needs_touch"]:
        _touch_last_seen(row["id"])
    return identity.Caller(
        actor=f"agent-key:{row['id']}",
        user_id=row["owner_user_id"],
        workspace_id=row["workspace_id"],
        agent=row["agent"],
        default_project=row["default_project"],
        default_niche=row["default_niche"],
        held=token,
    )
