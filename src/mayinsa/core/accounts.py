"""First-party user accounts: bcrypt password auth over fg_users.

Deliberately simple and standard (no third-party IdP).

ISOLATION / SWAP SEAM. This module is the ONLY place that writes user identity; reading
fg_users elsewhere is for whether an account is active. Callers (the login flows, the CLI)
depend solely on this interface: functions that take email/password and return a
plain user dict {id, email, name, is_active, is_admin, email_verified} with `id` a
string. To move auth to Supabase (or any IdP) later, reimplement THIS file against
that backend and drop the table — no caller changes, because identity flows out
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
from . import agent_keys
from .errors import EmailNotVerified, InvalidInput, NotFound

# bcrypt hashes at most 72 bytes and raises on longer input; enforce it up front so a
# long/multi-byte password is a clean 400, not an unhandled 500 on the signup path.
_MAX_PASSWORD_BYTES = 72

# A real bcrypt hash of a throwaway value. authenticate() runs a comparison against this
# when no user matches, so the "no such account" path costs the same ~one bcrypt as the
# "wrong password" path — response latency can't be used to enumerate registered emails.
_DUMMY_HASH = bcrypt.hashpw(secrets.token_bytes(16), bcrypt.gensalt()).decode("utf-8")


# In place of a hash, for an account that signs in another way: nothing typed ever matches it.
_NO_PASSWORD = "none"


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


def normal_email(email: str) -> str:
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
    email = normal_email(email)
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


def open_account(email: str, name: str | None = None) -> dict:
    """The account of this address, made now if there is none: without a password, and not
    yet confirmed. Signing up twice, or with somebody else's address, changes nothing."""
    email = normal_email(email)
    with system_tx() as cur:
        cur.execute("INSERT INTO fg_users (email, password_hash, name, email_verified) "
                    "VALUES (%s, %s, %s, false) ON CONFLICT (email) DO NOTHING",
                    (email, _NO_PASSWORD, _clean_name(name)))
    return get_user_by_email(email)


def confirm(user_id: str, name: str | None = None) -> None:
    """Its owner reads the inbox. ``name``: theirs, in case somebody else asked for the
    account before them."""
    with system_tx() as cur:
        cur.execute("UPDATE fg_users SET email_verified = true, name = coalesce(%s, name), "
                    "updated_at = now() WHERE id = %s AND NOT email_verified",
                    (_clean_name(name), user_id))


def has_password(user_id: str) -> bool:
    with system_cursor() as cur:
        cur.execute("SELECT 1 FROM fg_users WHERE id = %s AND password_hash <> %s",
                    (user_id, _NO_PASSWORD))
        return cur.fetchone() is not None


def drop_password(user_id: str) -> bool:
    """The account signs in another way from now on. Whatever got in with the password is out:
    every browser, every signed-in app and every agent key. False: it had none any more."""
    with system_tx() as cur:
        cur.execute("UPDATE fg_users SET password_hash = %s, session_version = session_version + 1, "
                    "failed_login_attempts = 0, locked_until = NULL, updated_at = now() "
                    "WHERE id = %s AND password_hash <> %s", (_NO_PASSWORD, user_id, _NO_PASSWORD))
        if cur.rowcount == 0:
            return False
        cur.execute("DELETE FROM fg_oauth_approvals WHERE user_id = %s", (user_id,))
        disconnect_apps(cur, user_id)
        agent_keys.revoke_all(cur, user_id)
        return True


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


def authenticate(email: str, password: str, *, known_user_id: str | None = None) -> dict | None:
    """Return the user row on valid credentials (and stamp last_login_at), else None.
    Enforces failed-login lockout and EmailNotVerified (only AFTER password match).

    Anybody can cause a lockout by guessing at somebody's address, so it does not hold for a
    browser that signed in to this account before (``known_user_id``, from its signed cookie);
    that one is held back by the limit on tries per network address."""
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
    locked = bool(u and u["locked_until"] is not None and u["locked_until"] > u["db_now"]
                  and u["id"] != known_user_id)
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


def operator_id() -> str | None:
    """The account that the server's own token and its command line act for: the one
    OPERATOR_USER_ID names, or the first administrator this server had. None while it has no
    accounts. When that one can't act it refuses: moving on to the next administrator would
    open somebody else's memory to a token that was never theirs."""
    if named := get_settings().operator_user_id:
        user = get_user(named)
    else:
        with system_cursor() as cur:
            cur.execute("SELECT id::text AS id, is_admin AND is_active AS is_active FROM fg_users "
                        "ORDER BY NOT is_admin, created_at, id LIMIT 1")
            user = cur.fetchone()
        if user is None:
            return None
    if not (user and user["is_active"]):
        raise NotFound("the account this server acts for is missing or switched off; "
                       "name an active one with OPERATOR_USER_ID")
    return user["id"]


def disconnect_apps(cur, user_id: str) -> None:
    """End every signed-in app's way to renew itself, and what is kept to spot a stolen one."""
    cur.execute("DELETE FROM fg_oauth_state WHERE kind IN ('refresh', 'code', 'used') "
                "AND data->>'sub' = %s", (user_id,))


def set_password(email: str, password: str) -> None:
    email = normal_email(email)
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
        disconnect_apps(cur, row["id"])


def set_active(email: str, active: bool) -> None:
    email = normal_email(email)
    with system_tx() as cur:
        cur.execute("UPDATE fg_users SET is_active = %s, session_version = session_version + 1, "
                    "updated_at = now() WHERE email = %s RETURNING id::text AS id", (active, email))
        row = cur.fetchone()
        if row is None:
            raise NotFound(f"no account for {email}")
        if not active:
            disconnect_apps(cur, row["id"])


def list_users() -> list[dict]:
    with system_tx() as cur:
        cur.execute(
            "SELECT email, name, is_active, is_admin, created_at, last_login_at "
            "FROM fg_users ORDER BY created_at"
        )
        return cur.fetchall()


def token_hash(raw: str) -> str:
    return hashlib.sha256((raw or "").encode("utf-8")).hexdigest()


def peek_token(raw_token: str, purpose: str) -> bool:
    """Read-only check that a token is valid, unused, un-expired, and for an active user."""
    if not raw_token or not purpose:
        return False
    digest = token_hash(raw_token)
    with system_cursor() as cur:
        cur.execute(
            "SELECT 1 FROM fg_account_tokens t "
            "JOIN fg_users u ON u.id = t.user_id "
            "WHERE t.token_hash = %s AND t.purpose = %s AND t.used_at IS NULL "
            "AND t.expires_at > now() AND u.is_active = true",
            (digest, purpose),
        )
        return cur.fetchone() is not None


def confirm_email(raw_token: str, password: str) -> dict | None:
    """Activate the account a confirmation link belongs to, for whoever has both the link and
    the account's password; None when the link is dead.

    The link alone is not enough. Anybody can sign up with somebody else's address: if opening
    the mail activated that account, the stranger's password would keep working on it. The
    owner of the address, who doesn't know it, chooses their own by resetting it."""
    if not raw_token:
        return None
    digest = token_hash(raw_token)
    alive = ("t.token_hash = %s AND t.purpose = 'verify_email' AND t.used_at IS NULL "
             "AND t.expires_at > now() AND u.id = t.user_id AND u.is_active = true")
    with system_cursor() as cur:
        cur.execute(f"SELECT u.password_hash FROM fg_account_tokens t, fg_users u WHERE {alive}",
                    (digest,))
        held = cur.fetchone()
    if held is None:
        return None
    if not verify_password(password, held["password_hash"]):
        raise InvalidInput("That is not this account's password.")
    with system_tx() as cur:
        # The hash again: a reset between the check and here has chosen another password.
        cur.execute("UPDATE fg_account_tokens t SET used_at = now() FROM fg_users u "
                    f"WHERE {alive} AND u.password_hash = %s RETURNING u.id::text AS id",
                    (digest, held["password_hash"]))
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
    password, clear lockout, and end every other way in: sessions, signed-in apps and agent
    keys. Whoever got in with the old password may have made any of them."""
    _check_password(new_password)
    if not raw_token:
        return None
    digest = token_hash(raw_token)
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
            "UPDATE fg_account_tokens SET used_at = now() WHERE user_id = %s AND used_at IS NULL",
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
        disconnect_apps(cur, uid)
        agent_keys.revoke_all(cur, uid)
        return user


def require_password(user_id: str, password: str) -> None:
    """Before something that cannot be undone. A wrong one counts as a wrong sign-in."""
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
    if not u or locked or not u["is_active"]:
        raise InvalidInput("Incorrect password.")
    if not ok:
        _increment_failed_attempts(u["id"], settings)
        raise InvalidInput("Incorrect password.")
