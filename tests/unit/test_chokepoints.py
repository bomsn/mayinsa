"""Rules that hold only where every write path converges, checked in the source.

A merge must point straight at the final item, and a purge must take what was merged
into the item with it. Both broke more than once when a second path reached the same
state without the rule (confirming a proposal linked without re-pointing; purging an
already-forgotten item skipped what was merged into it). So the rule lives in one
function each, and this test fails when anything else in the core makes the same move.
DB-free: it reads the source.
"""

from __future__ import annotations

import ast
from pathlib import Path

CORE = Path(__file__).resolve().parents[2] / "src" / "mayinsa" / "core"


def _calls(predicate) -> list[tuple[str, str]]:
    """(file, enclosing function) of every call in the core matching ``predicate``."""
    found = []
    for path in sorted(CORE.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(fn):
                if isinstance(node, ast.Call) and predicate(node):
                    found.append((path.name, fn.name))
    return sorted(set(found))


def _method(node: ast.Call, name: str) -> bool:
    return isinstance(node.func, ast.Attribute) and node.func.attr == name


def _function(node: ast.Call, name: str) -> bool:
    return isinstance(node.func, ast.Name) and node.func.id == name


def test_only_merge_link_creates_a_merge():
    def merge_link(node):
        return _method(node, "add_link") and any(
            isinstance(a, ast.Constant) and a.value == "merged_into" for a in node.args)
    assert _calls(merge_link) == [("memories.py", "_merge_link")]
    # and it re-points what was merged into the source
    assert _calls(lambda n: _method(n, "repoint_merges")) == [("memories.py", "_merge_link")]


def test_only_purge_item_purges():
    assert _calls(lambda n: _function(n, "_purge")) == [("memories.py", "_purge_item")]
    assert _calls(lambda n: _method(n, "delete_memory")) == [("memories.py", "_purge")]


def test_only_an_import_writes_rows_as_given():
    """The restore methods write ids, item numbers, times and links exactly as a file
    says, past every rule the write path keeps (merges, numbering, dedup). Only the
    import may call them, after checking the whole file (transfer.parse)."""
    restores = ("restore_project", "restore_niche", "restore_type", "restore_versions",
                "set_successors", "restore_links", "lock_project")
    # (import_'s locks sit in its retried once(); a walk of import_ meets them too)
    assert _calls(lambda n: any(_method(n, m) for m in restores)) == [
        ("transfer.py", "_restore"), ("transfer.py", "import_"), ("transfer.py", "once")]


def test_only_audit_decline_logs_decline_proposal():
    def decline_audit(node):
        return _method(node, "audit") and any(
            isinstance(a, ast.Constant) and a.value == "decline_proposal" for a in node.args)
    assert _calls(decline_audit) == [("memories.py", "_audit_decline")]


def test_only_agent_keys_writes_fg_agent_keys():
    """Per-agent key minting, hashing, auditing, and revocation live solely in
    core/agent_keys.py so no other module can bypass hashing or audit logging."""
    def touches_table(node):
        return _method(node, "execute") and any(
            isinstance(sub, ast.Constant) and isinstance(sub.value, str)
            and "fg_agent_keys" in sub.value
            for a in node.args for sub in ast.walk(a)
        )
    assert _calls(touches_table) == [
        ("agent_keys.py", "_touch_last_seen"),
        ("agent_keys.py", "authenticate"),
        ("agent_keys.py", "create_key"),
        ("agent_keys.py", "list_keys"),
        ("agent_keys.py", "revoke_key"),
    ]


def test_board_cleanup_is_wired_into_merge_purge_and_forget():
    """Merging, forgetting, and purging an item must always clean up its board state and
    repoint/clear any items blocked on it so forgotten/merged items never linger."""
    expected = [
        ("memories.py", "_merge_link"),
        ("memories.py", "_purge_item"),
        ("memories.py", "forget"),
    ]
    assert _calls(lambda n: _method(n, "delete_board")) == expected
    assert _calls(lambda n: _method(n, "repoint_board_blocker")) == expected


def test_handoff_note_lifecycle_is_wired_into_merge_purge_and_forget():
    """Handoff notes attached to an item must repoint on merge, auto-ack on soft forget,
    and be hard-deleted when the item is purged."""
    assert _calls(lambda n: _method(n, "repoint_item_notes")) == [("memories.py", "_merge_link")]
    assert _calls(lambda n: _method(n, "ack_item_notes")) == [("memories.py", "forget")]
    assert _calls(lambda n: _method(n, "delete_item_notes")) == [("memories.py", "_purge_item")]


def test_only_auth_and_key_bookkeeping_bypass_tenant_rls():
    """Only accounts, OAuth state, and agent-key auth/touch may call system_tx/system_cursor
    without tenant RLS switching; every core tenant module must stay RLS-bound."""
    def sys_db(node):
        return (
            _function(node, "system_tx")
            or _function(node, "system_cursor")
            or (_method(node, "system_tx") or _method(node, "system_cursor"))
        )

    assert _calls(sys_db) == [
        ("accounts.py", "_increment_failed_attempts"),
        ("accounts.py", "authenticate"),
        ("accounts.py", "consume_reset_token"),
        ("accounts.py", "count_users"),
        ("accounts.py", "create_user"),
        ("accounts.py", "default_operator_user_id"),
        ("accounts.py", "delete_account"),
        ("accounts.py", "get_user"),
        ("accounts.py", "get_user_by_email"),
        ("accounts.py", "issue_token"),
        ("accounts.py", "list_users"),
        ("accounts.py", "peek_token"),
        ("accounts.py", "set_active"),
        ("accounts.py", "set_password"),
        ("accounts.py", "verify_email_token"),
        ("agent_keys.py", "_touch_last_seen"),
        ("agent_keys.py", "authenticate"),
        ("oauth_state.py", "__len__"),
        ("oauth_state.py", "__setitem__"),
        ("oauth_state.py", "approve"),
        ("oauth_state.py", "approved"),
        ("oauth_state.py", "evict_oldest"),
        ("oauth_state.py", "get"),
        ("oauth_state.py", "list_connections"),
        ("oauth_state.py", "pop"),
        ("oauth_state.py", "revoke_connection"),
        ("oauth_state.py", "rotate_refresh"),
        ("oauth_state.py", "sweep"),
    ]
