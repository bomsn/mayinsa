"""The links an account gets by email: confirm the address, choose a new password.

A link that could not be sent is reported and never breaks the page that asked for it."""

from __future__ import annotations

import secrets
import smtplib

from ..db import system_cursor, system_tx
from . import accounts, faults, mailer
from .errors import InvalidInput, MemError

_CONFIRM_TTL = 24 * 3600
_RESET_TTL = 3600
_TOKEN_PURPOSES = ("verify_email", "reset_password")
# Links of one kind an account may be mailed in an hour; the earlier ones stay valid.
_MAX_LINKS = 5


def issue_token(user_id: str, purpose: str, *, ttl_seconds: int) -> str:
    """Mint a single-use SHA-256-hashed token. Existing unused tokens remain valid until
    consumed (preventing unauthenticated resend/forgot-password DoS on active inbox links);
    we prune old unconsumed tokens past the newest so table growth stays bounded."""
    if purpose not in _TOKEN_PURPOSES:
        raise InvalidInput("invalid token purpose")
    if ttl_seconds <= 0:
        raise InvalidInput("ttl_seconds must be positive")
    raw = secrets.token_urlsafe(32)
    digest = accounts.token_hash(raw)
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
            "  ORDER BY created_at DESC OFFSET %s"
            ")",
            (user_id, purpose, _MAX_LINKS),
        )
    return raw


def may_mail_a_link(user_id: str, purpose: str) -> bool:
    """Whether one more link of this kind may be mailed now, so that nobody can fill
    somebody's inbox by asking for links again and again."""
    with system_cursor() as cur:
        cur.execute("SELECT count(*) AS n FROM fg_account_tokens WHERE user_id = %s "
                    "AND purpose = %s AND used_at IS NULL AND created_at > now() - interval '1 hour'",
                    (user_id, purpose))
        return cur.fetchone()["n"] < _MAX_LINKS


def _delivered(send, *args, **kwargs) -> bool:
    try:
        send(*args, **kwargs)
        return True
    except (OSError, RuntimeError, smtplib.SMTPException, MemError) as e:
        faults.report(faults.Fault.MAIL, e)
        return False


def send_confirmation(user: dict, base_url: str) -> bool:
    token = issue_token(user["id"], "verify_email", ttl_seconds=_CONFIRM_TTL)
    return _delivered(mailer.send_verification_email, user["email"],
                      f"{base_url}/verify-email?token={token}", name=user.get("name"))


def resend_confirmation(user: dict | None, base_url: str) -> None:
    if (user and user["is_active"] and not user["email_verified"]
            and may_mail_a_link(user["id"], "verify_email")):
        send_confirmation(user, base_url)


def send_reset(user: dict | None, base_url: str) -> None:
    if (user and user["is_active"] and accounts.has_password(user["id"])
            and may_mail_a_link(user["id"], "reset_password")):
        token = issue_token(user["id"], "reset_password", ttl_seconds=_RESET_TTL)
        _delivered(mailer.send_password_reset_email, user["email"],
                   f"{base_url}/reset-password?token={token}")
