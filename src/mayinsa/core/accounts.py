"""First-party user accounts: bcrypt password auth over fg_users.

Deliberately simple and standard (no third-party IdP). This is the SaaS foundation
and the connector login gate. Mail-dependent flows (email verification, password
reset, magic link) are deferred; the schema (email_verified) already supports them.

ISOLATION / SWAP SEAM. This module is the ONLY place that reads or writes user
identity — nothing else touches fg_users. Callers (the OAuth login flow, the CLI)
depend solely on this interface: functions that take email/password and return a
plain user dict {id, email, name, is_active, is_admin, email_verified} with `id` a
string. To move auth to Supabase (or any IdP) later, reimplement THIS file against
that backend and drop migration 0007 — no caller changes, because identity flows out
only as the user `id` (the issued token's `sub`) and this dict shape.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from uuid import UUID

import bcrypt

from ..config import get_settings
from ..db import system_cursor, system_tx
from . import trigram
from .errors import EmailNotVerified, InvalidInput, NotFound

# bcrypt hashes at most 72 bytes and raises on longer input; enforce it up front so a
# long/multi-byte password is a clean 400, not an unhandled 500 on the signup path.
_MAX_PASSWORD_BYTES = 72

# A real bcrypt hash of a throwaway value. authenticate() runs a comparison against this
# when no user matches, so the "no such account" path costs the same ~one bcrypt as the
# "wrong password" path — response latency can't be used to enumerate registered emails.
_DUMMY_HASH = bcrypt.hashpw(secrets.token_bytes(16), bcrypt.gensalt()).decode("utf-8")


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))
    except (ValueError, TypeError):
        return False


def _check_password(password: str) -> None:
    if "\x00" in (password or ""):
        raise InvalidInput("password contains invalid characters")
    if len(password or "") < 8:
        raise InvalidInput("password must be at least 8 characters")
    if len((password or "").encode("utf-8")) > _MAX_PASSWORD_BYTES:
        raise InvalidInput(f"password must be at most {_MAX_PASSWORD_BYTES} bytes")


# Strict single-address email guard: prevents comma-separated SMTP multi-recipient relay
# abuse, header injection (CR/LF), whitespace/angle-brackets, and template brace injection.
_EMAIL_RE = re.compile(
    r"^[^@\s,;<>\"'{}\\\x00-\x1f\x7f]+@[^@\s,;<>\"'{}\\\x00-\x1f\x7f]+\.[^@\s,;<>\"'{}\\\x00-\x1f\x7f]{2,}$"
)


def _normalize_email(email: str) -> str:
    email = (email or "").strip().lower()
    if len(email) > 254 or not _EMAIL_RE.match(email):
        raise InvalidInput("a valid email address is required")
    return email


def _clean_name(name: str | None) -> str | None:
    if name is None:
        return None
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", str(name)).strip()
    return cleaned[:120] or None


def create_user(email: str, password: str, *, name: str | None = None,
                is_admin: bool = False, email_verified: bool | None = None) -> dict:
    email = _normalize_email(email)
    _check_password(password)
    clean_name = _clean_name(name)
    pw_hash = hash_password(password)
    verified = (not get_settings().require_email_verification
                if email_verified is None else bool(email_verified))
    with system_tx() as cur:
        # Atomic insert-or-nothing: the citext UNIQUE(email) constraint is the sole
        # arbiter, so two concurrent signups for the same email resolve without a
        # SELECT-then-INSERT race (which would otherwise raise UniqueViolation -> 500).
        cur.execute(
            "INSERT INTO fg_users (email, password_hash, name, is_admin, email_verified) "
            "VALUES (%s, %s, %s, %s, %s) "
            "ON CONFLICT (email) DO NOTHING "
            "RETURNING id::text AS id, email, name, is_admin, is_active, email_verified, session_version",
            (email, pw_hash, clean_name, is_admin, verified),
        )
        row = cur.fetchone()
        if row is None:
            raise InvalidInput("an account with this email already exists")
        return row


def _increment_failed_attempts(user_id: str, settings) -> None:
    """Atomically increment failed login attempts in SQL so concurrent bursts cannot bypass lockout."""
    max_attempts = settings.login_max_attempts
    lockout_secs = settings.login_lockout_seconds
    if max_attempts <= 0 or lockout_secs <= 0:
        return
    with system_tx() as cur:
        cur.execute(
            """
            UPDATE fg_users SET
                failed_login_attempts = CASE
                    WHEN locked_until IS NOT NULL AND locked_until <= now() THEN 1
                    ELSE coalesce(failed_login_attempts, 0) + 1
                END,
                locked_until = CASE
                    WHEN (CASE
                            WHEN locked_until IS NOT NULL AND locked_until <= now() THEN 1
                            ELSE coalesce(failed_login_attempts, 0) + 1
                          END) >= %s
                        THEN now() + make_interval(secs => %s)
                    ELSE NULL
                END
            WHERE id = %s
            """,
            (max_attempts, lockout_secs, user_id),
        )


def authenticate(email: str, password: str) -> dict | None:
    """Return the user row on valid credentials (and stamp last_login_at), else None.
    Enforces failed-login lockout and EmailNotVerified (only AFTER password match)."""
    clean = (email or "").strip().lower()
    settings = get_settings()
    bad_email = not clean or len(clean) > 254 or "\x00" in clean
    u = None
    if not bad_email:
        with system_cursor() as cur:
            cur.execute(
                "SELECT id::text AS id, email, name, password_hash, is_active, is_admin, "
                "email_verified, session_version, failed_login_attempts, locked_until, now() AS db_now "
                "FROM fg_users WHERE email = %s",
                (clean,),
            )
            u = cur.fetchone()
    locked = bool(u and u["locked_until"] is not None and u["locked_until"] > u["db_now"])
    # Run bcrypt outside any open DB transaction so slow hashing never holds connections/locks.
    ok = verify_password(password, u["password_hash"] if (u and not locked) else _DUMMY_HASH)
    if bad_email or not u or locked:
        return None
    if not ok:
        _increment_failed_attempts(u["id"], settings)
        return None
    if not u["is_active"]:
        return None
    if settings.require_email_verification and not u["email_verified"]:
        with system_tx() as cur:
            cur.execute(
                "UPDATE fg_users SET failed_login_attempts = 0, locked_until = NULL WHERE id = %s",
                (u["id"],),
            )
        raise EmailNotVerified(
            "Please verify your email address before signing in. "
            "Check your inbox or request a new verification link."
        )
    with system_tx() as cur:
        cur.execute(
            "UPDATE fg_users SET failed_login_attempts = 0, locked_until = NULL, "
            "last_login_at = now() WHERE id = %s",
            (u["id"],),
        )
    for col in ("password_hash", "failed_login_attempts", "locked_until", "db_now"):
        u.pop(col, None)
    return u


def get_user(user_id: str) -> dict | None:
    try:
        uid = str(UUID(user_id))
    except (ValueError, TypeError):
        return None
    with system_cursor() as cur:
        cur.execute(
            "SELECT id::text AS id, email, name, is_active, is_admin, email_verified, session_version "
            "FROM fg_users WHERE id = %s",
            (uid,),
        )
        return cur.fetchone()


def get_user_by_email(email: str) -> dict | None:
    clean = (email or "").strip().lower()
    if not clean or len(clean) > 254 or not _EMAIL_RE.match(clean):
        return None
    with system_cursor() as cur:
        cur.execute(
            "SELECT id::text AS id, email, name, is_active, is_admin, email_verified, session_version "
            "FROM fg_users WHERE email = %s",
            (clean,),
        )
        return cur.fetchone()


def default_operator_user_id() -> str | None:
    """Earliest active admin user id used as the workspace owner for the static API token."""
    with system_cursor() as cur:
        cur.execute(
            "SELECT id::text AS id FROM fg_users "
            "WHERE is_admin = true AND is_active = true "
            "ORDER BY created_at, id LIMIT 1"
        )
        row = cur.fetchone()
        return row["id"] if row else None


def set_password(email: str, password: str) -> None:
    email = _normalize_email(email)
    _check_password(password)
    pw_hash = hash_password(password)
    with system_tx() as cur:
        cur.execute(
            "UPDATE fg_users SET password_hash = %s, failed_login_attempts = 0, locked_until = NULL, "
            "session_version = session_version + 1, updated_at = now() "
            "WHERE email = %s RETURNING id::text AS id",
            (pw_hash, email),
        )
        row = cur.fetchone()
        if row is None:
            raise NotFound(f"no account for {email}")
        cur.execute(
            "DELETE FROM fg_oauth_state WHERE kind IN ('refresh', 'code') AND data->>'sub' = %s",
            (row["id"],),
        )


def set_active(email: str, active: bool) -> None:
    email = _normalize_email(email)
    with system_tx() as cur:
        cur.execute(
            "UPDATE fg_users SET is_active = %s, session_version = session_version + 1, "
            "updated_at = now() WHERE email = %s RETURNING id::text AS id",
            (active, email),
        )
        row = cur.fetchone()
        if row is None:
            raise NotFound(f"no account for {email}")
        if not active:
            cur.execute(
                "DELETE FROM fg_oauth_state WHERE kind IN ('refresh', 'code') AND data->>'sub' = %s",
                (row["id"],),
            )


def list_users() -> list[dict]:
    with system_tx() as cur:
        cur.execute(
            "SELECT email, name, is_active, is_admin, created_at, last_login_at "
            "FROM fg_users ORDER BY created_at"
        )
        return cur.fetchall()


def count_users() -> int:
    with system_tx() as cur:
        cur.execute("SELECT count(*) AS n FROM fg_users")
        return int(cur.fetchone()["n"])


_TOKEN_PURPOSES = ("verify_email", "reset_password")


def _token_hash(raw: str) -> str:
    return hashlib.sha256((raw or "").encode("utf-8")).hexdigest()


def issue_token(user_id: str, purpose: str, *, ttl_seconds: int) -> str:
    """Mint a single-use SHA-256-hashed token. Existing unused tokens remain valid until
    consumed (preventing unauthenticated resend/forgot-password DoS on active inbox links);
    we prune old unconsumed tokens past the 5 newest so table growth stays bounded."""
    if purpose not in _TOKEN_PURPOSES:
        raise InvalidInput("invalid token purpose")
    if ttl_seconds <= 0:
        raise InvalidInput("ttl_seconds must be positive")
    raw = secrets.token_urlsafe(32)
    digest = _token_hash(raw)
    with system_tx() as cur:
        cur.execute("DELETE FROM fg_account_tokens WHERE expires_at < now() - interval '24 hours'")
        cur.execute(
            "INSERT INTO fg_account_tokens (token_hash, user_id, purpose, expires_at) "
            "VALUES (%s, %s, %s, now() + make_interval(secs => %s))",
            (digest, user_id, purpose, ttl_seconds),
        )
        cur.execute(
            "DELETE FROM fg_account_tokens WHERE token_hash IN ("
            "  SELECT token_hash FROM fg_account_tokens "
            "  WHERE user_id = %s AND purpose = %s AND used_at IS NULL "
            "  ORDER BY created_at DESC OFFSET 5"
            ")",
            (user_id, purpose),
        )
    return raw


def peek_token(raw_token: str, purpose: str) -> bool:
    """Read-only check that a token is valid, unused, un-expired, and for an active user."""
    if not raw_token or purpose not in _TOKEN_PURPOSES:
        return False
    digest = _token_hash(raw_token)
    with system_cursor() as cur:
        cur.execute(
            "SELECT 1 FROM fg_account_tokens t "
            "JOIN fg_users u ON u.id = t.user_id "
            "WHERE t.token_hash = %s AND t.purpose = %s AND t.used_at IS NULL "
            "AND t.expires_at > now() AND u.is_active = true",
            (digest, purpose),
        )
        return cur.fetchone() is not None


def verify_email_token(raw_token: str) -> dict | None:
    """Atomically consume a verify_email token, expire other unused verify tokens, and activate user."""
    if not raw_token:
        return None
    digest = _token_hash(raw_token)
    with system_tx() as cur:
        cur.execute(
            "UPDATE fg_account_tokens t SET used_at = now() FROM fg_users u "
            "WHERE t.token_hash = %s AND t.purpose = 'verify_email' "
            "AND t.used_at IS NULL AND t.expires_at > now() "
            "AND u.id = t.user_id AND u.is_active = true "
            "RETURNING u.id::text AS id",
            (digest,),
        )
        hit = cur.fetchone()
        if hit is None:
            return None
        cur.execute(
            "UPDATE fg_account_tokens SET used_at = now() "
            "WHERE user_id = %s AND purpose = 'verify_email' AND used_at IS NULL",
            (hit["id"],),
        )
        cur.execute(
            "UPDATE fg_users SET email_verified = true, updated_at = now() WHERE id = %s "
            "RETURNING id::text AS id, email, name, is_active, is_admin, email_verified, session_version",
            (hit["id"],),
        )
        return cur.fetchone()


def consume_reset_token(raw_token: str, new_password: str) -> dict | None:
    """Validate password strength first, then atomically consume the reset token, update
    password, bump session_version, clear lockout, and revoke OAuth refresh + auth codes."""
    _check_password(new_password)
    if not raw_token:
        return None
    digest = _token_hash(raw_token)
    pw_hash = hash_password(new_password)
    with system_tx() as cur:
        cur.execute(
            "UPDATE fg_account_tokens t SET used_at = now() FROM fg_users u "
            "WHERE t.token_hash = %s AND t.purpose = 'reset_password' "
            "AND t.used_at IS NULL AND t.expires_at > now() "
            "AND u.id = t.user_id AND u.is_active = true "
            "RETURNING u.id::text AS id",
            (digest,),
        )
        hit = cur.fetchone()
        if hit is None:
            return None
        uid = hit["id"]
        cur.execute(
            "UPDATE fg_account_tokens SET used_at = now() "
            "WHERE user_id = %s AND purpose = 'reset_password' AND used_at IS NULL",
            (uid,),
        )
        cur.execute(
            "UPDATE fg_users SET password_hash = %s, email_verified = true, "
            "failed_login_attempts = 0, locked_until = NULL, "
            "session_version = session_version + 1, updated_at = now() "
            "WHERE id = %s "
            "RETURNING id::text AS id, email, name, is_active, is_admin, email_verified, session_version",
            (pw_hash, uid),
        )
        user = cur.fetchone()
        cur.execute(
            "DELETE FROM fg_oauth_state WHERE kind IN ('refresh', 'code') AND data->>'sub' = %s",
            (uid,),
        )
        return user


def delete_account(user_id: str, password: str) -> None:
    """Permanently delete a user and all tenant-owned data (GDPR hard delete, PII scrubbed)."""
    settings = get_settings()
    with system_cursor() as cur:
        cur.execute(
            "SELECT id::text AS id, email, password_hash, is_active, is_admin, "
            "locked_until, now() AS db_now "
            "FROM fg_users WHERE id = %s",
            (user_id,),
        )
        u = cur.fetchone()
    locked = bool(u and u["locked_until"] is not None and u["locked_until"] > u["db_now"])
    ok = verify_password(password, u["password_hash"] if (u and not locked) else _DUMMY_HASH)
    if not u or locked:
        raise InvalidInput("Incorrect password.")
    if not u["is_active"]:
        raise InvalidInput("Incorrect password.")
    if not ok:
        _increment_failed_attempts(u["id"], settings)
        raise InvalidInput("Incorrect password.")

    redacted_actor = f"deleted-user:{user_id[:8]}"
    with system_tx() as cur:
        cur.execute(
            "SELECT id::text AS id, email, is_active, is_admin FROM fg_users WHERE id = %s FOR UPDATE",
            (user_id,),
        )
        locked_u = cur.fetchone()
        if not locked_u or not locked_u["is_active"]:
            raise InvalidInput("Incorrect password.")
        if locked_u["is_admin"]:
            cur.execute(
                "SELECT count(*) AS n FROM fg_users "
                "WHERE is_admin = true AND is_active = true AND id <> %s",
                (user_id,),
            )
            if int(cur.fetchone()["n"]) == 0:
                raise InvalidInput("Cannot delete the sole active administrator account.")
        cur.execute(
            "UPDATE fg_audit_log SET actor = %s, detail = jsonb_build_object('redacted', true) "
            "WHERE actor = %s",
            (redacted_actor, locked_u["email"]),
        )
        cur.execute("DELETE FROM fg_oauth_approvals WHERE user_id = %s", (user_id,))
        cur.execute(
            "DELETE FROM fg_oauth_state WHERE kind IN ('refresh', 'code') AND data->>'sub' = %s",
            (user_id,),
        )
        cur.execute("DELETE FROM fg_account_tokens WHERE user_id = %s", (user_id,))
        cur.execute("DELETE FROM fg_projects WHERE owner_user_id = %s", (user_id,))
        cur.execute("DELETE FROM fg_users WHERE id = %s", (user_id,))
        cur.execute(
            "INSERT INTO fg_audit_log (memory_id, action, actor, detail) "
            "VALUES (%s, 'delete_account', %s, '{}'::jsonb)",
            (user_id, redacted_actor),
        )
    trigram.forget_cached()
