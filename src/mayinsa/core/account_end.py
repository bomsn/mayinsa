"""An account that ends: its owner's rows go, and what the log says about them with it."""

from __future__ import annotations

from ..db import system_tx
from . import accounts, trigram
from .errors import InvalidInput, NotFound


def _scrub_log(cur, user_id: str, email: str, redacted_actor: str) -> None:
    """Take out what the log says about an account: rows they or their agents caused, and rows
    about their memories and keys, whoever caused those."""
    cur.execute(
        "UPDATE fg_audit_log SET actor = %(redacted)s, "
        "       detail = jsonb_build_object('redacted', true) "
        "WHERE actor IN (%(email)s, 'user:' || %(id)s::text) "
        "   OR actor IN (SELECT 'agent-key:' || id FROM fg_agent_keys WHERE owner_user_id = %(id)s::uuid) "
        "   OR memory_id IN (SELECT id FROM fg_agent_keys WHERE owner_user_id = %(id)s::uuid "
        "                    UNION ALL SELECT id FROM fg_projects WHERE owner_user_id = %(id)s::uuid "
        "                    UNION ALL SELECT m.id FROM fg_memories m "
        "                      JOIN fg_projects p ON p.id = m.project_id "
        "                     WHERE p.owner_user_id = %(id)s::uuid) "
        "   OR detail->>'project_id' IN "
        "      (SELECT id::text FROM fg_projects WHERE owner_user_id = %(id)s::uuid)",
        {"redacted": redacted_actor, "email": email, "id": user_id},
    )


def delete_account(user_id: str, password: str) -> None:
    accounts.require_password(user_id, password)
    erase(user_id)


def erase(user_id: str) -> None:
    """Permanently delete a user and all tenant-owned data (GDPR hard delete, PII scrubbed).
    Whoever asks has shown already that it is theirs."""
    redacted_actor = f"deleted-user:{user_id[:8]}"
    account = accounts.get_user(user_id)
    runs_server = bool(account and account["is_admin"]) and accounts.operator_id() == user_id
    with system_tx() as cur:
        cur.execute(
            "SELECT id::text AS id, email, is_active, is_admin FROM fg_users WHERE id = %s FOR UPDATE",
            (user_id,),
        )
        locked_u = cur.fetchone()
        if not locked_u or not locked_u["is_active"]:
            raise NotFound("this account no longer exists")
        if locked_u["is_admin"]:
            cur.execute(
                "SELECT count(*) AS n FROM fg_users "
                "WHERE is_admin = true AND is_active = true AND id <> %s",
                (user_id,),
            )
            if int(cur.fetchone()["n"]) == 0:
                raise InvalidInput("Cannot delete the sole active administrator account.")
            if runs_server:
                raise InvalidInput("The server itself acts for this account. Name another "
                                   "administrator with OPERATOR_USER_ID first.")
        _scrub_log(cur, user_id, locked_u["email"], redacted_actor)
        cur.execute("DELETE FROM fg_oauth_approvals WHERE user_id = %s", (user_id,))
        accounts.disconnect_apps(cur, user_id)
        cur.execute("DELETE FROM fg_account_tokens WHERE user_id = %s", (user_id,))
        cur.execute("DELETE FROM fg_projects WHERE owner_user_id = %s", (user_id,))
        cur.execute("DELETE FROM fg_users WHERE id = %s", (user_id,))
        cur.execute(
            "INSERT INTO fg_audit_log (memory_id, action, actor, detail) "
            "VALUES (%s, 'delete_account', %s, '{}'::jsonb)",
            (user_id, redacted_actor),
        )
    trigram.forget_cached()
