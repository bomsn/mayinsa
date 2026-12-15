"""Hosted per-agent API keys: SHA-256 hashed credentials over fg_agent_keys.

Server-only (Postgres). Each key authenticates one named agent handle with optional
default project and default department (niche), setting the server-side Caller so an
agent cannot spoof or drift its handle across sessions.

Tenant-scoped via ``owner_user_id`` and Postgres row-level security (``mayinsa_rls``);
unowned legacy keys are rejected once any user account exists.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
from uuid import UUID

from .. import identity, names
from ..config import get_settings
from ..db import cursor, system_cursor, system_tx, tenant_user_id, tx
from . import hygiene, refs, taxonomy
from .errors import InvalidInput, NotFound

logger = logging.getLogger(names.APP)

# Distinct prefix so secret scanners, hygiene lint, and BearerAuthMiddleware recognize
# Mayinsa agent keys before touching Postgres.
KEY_PREFIX = f"{names.APP}_ak_"
_KEY_SECRET_BYTES = 32  # 256 bits -> 43 urlsafe base64 chars
_MIN_KEY_LEN = len(KEY_PREFIX) + 32
_MAX_ACTIVE_KEYS = 500
_MAX_NICHE_PATH_CHARS = 256
_MAX_NICHE_DEPTH = 8
# Transaction-scoped advisory lock serializing active-key cap enforcement (next to
# migrate.py's 8237651 and post_deploy.py's 8237652).
_CREATE_LOCK_KEY = 8237653
_touch_failed_logged = False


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
    agent_slug = taxonomy.slugify_agent(agent)
    proj_raw = hygiene.given(default_project)
    niche_raw = hygiene.given(default_niche)

    proj_slug: str | None = None
    if proj_raw is not None:
        proj_slug = taxonomy.slugify(proj_raw)

    niche_path: str | None = None
    if niche_raw is not None:
        if niche_raw.strip() == taxonomy.PROJECT_WIDE:
            raise InvalidInput(
                "'/' is project-wide; leave default department empty for project-wide"
            )
        niche_path = taxonomy.validate_niche_path(niche_raw)
        if len(niche_path) > _MAX_NICHE_PATH_CHARS or niche_path.count("/") + 1 > _MAX_NICHE_DEPTH:
            raise InvalidInput(
                f"default department must be at most {_MAX_NICHE_PATH_CHARS} chars and "
                f"{_MAX_NICHE_DEPTH} levels deep"
            )
        if proj_slug == refs.GLOBAL_SLUG:
            raise InvalidInput(
                "the global project does not use departments; leave default department empty"
            )

    owner_id = tenant_user_id()
    raw = KEY_PREFIX + secrets.token_urlsafe(_KEY_SECRET_BYTES)
    digest = _digest(raw)
    prefix = _prefix(raw)

    with tx() as cur:
        # Serialize concurrent key creation per tenant so _MAX_ACTIVE_KEYS cannot be
        # exceeded under READ COMMITTED (no SELECT-then-INSERT race).
        if owner_id is not None:
            cur.execute("SELECT pg_advisory_xact_lock(%s, hashtext(%s))", (_CREATE_LOCK_KEY, owner_id))
        else:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (_CREATE_LOCK_KEY,))
        if proj_slug is not None:
            cur.execute(
                "SELECT slug FROM fg_projects WHERE slug = %s AND archived_at IS NULL",
                (proj_slug,),
            )
            if cur.fetchone() is None:
                raise NotFound(f"project {proj_slug!r} does not exist")

        cur.execute("SELECT count(*) AS n FROM fg_agent_keys WHERE revoked_at IS NULL")
        quota = get_settings().quota_max_agent_keys
        cap = min(_MAX_ACTIVE_KEYS, quota) if (owner_id is not None and quota > 0) else _MAX_ACTIVE_KEYS
        if int(cur.fetchone()["n"]) >= cap:
            raise InvalidInput(
                f"at most {cap} active agent keys are allowed; revoke unused keys first"
            )

        cur.execute(
            """
            INSERT INTO fg_agent_keys
                (owner_user_id, agent, key_hash, key_prefix, default_project, default_niche, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING id::text AS id, agent, key_prefix, default_project, default_niche,
                      created_by, created_at, last_seen_at, revoked_at
            """,
            (owner_id, agent_slug, digest, prefix, proj_slug, niche_path, actor),
        )
        row = cur.fetchone()
        detail = {
            "agent": agent_slug,
            "key_prefix": prefix,
            "default_project": proj_slug,
            "default_niche": niche_path,
        }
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


def _touch_last_seen(key_id: str) -> None:
    """Best-effort, throttled last_seen_at stamp: SKIP LOCKED + async commit so hot
    concurrent requests from one agent never wait on a row lock or WAL flush."""
    global _touch_failed_logged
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
    except Exception:  # noqa: BLE001 - bookkeeping must never break authentication
        if not _touch_failed_logged:
            _touch_failed_logged = True
            logger.warning("agent key last_seen_at update failed", exc_info=True)


def authenticate(token: str) -> identity.Caller | None:
    """Resolve a raw per-agent bearer key into a server-side Caller, or None when invalid,
    revoked, or owned by a deactivated user. Always checks the live database."""
    if not is_agent_key(token):
        return None
    digest = _digest(token)
    with system_cursor() as cur:
        cur.execute(
            """
            SELECT k.id::text AS id, k.owner_user_id::text AS owner_user_id,
                   k.agent, k.key_hash, k.default_project, k.default_niche,
                   (k.last_seen_at IS NULL OR k.last_seen_at < now() - interval '1 minute') AS needs_touch
            FROM fg_agent_keys k
            LEFT JOIN fg_users u ON u.id = k.owner_user_id
            WHERE k.key_hash = %s
              AND k.revoked_at IS NULL
              AND (u.is_active = true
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
        agent=row["agent"],
        default_project=row["default_project"],
        default_niche=row["default_niche"],
    )
