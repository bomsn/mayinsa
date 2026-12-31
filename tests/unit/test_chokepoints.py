"""Rules that hold only where every write path converges, checked in the source.

A merge must point straight at the final item, and a purge must take what was merged
into the item with it. More than one path leads there (confirming a proposal, purging an item
that was forgotten before), so the rule lives in one
function each, and this test fails when anything else in the core makes the same move.
DB-free: it reads the source.
"""

from __future__ import annotations

import ast
from pathlib import Path

CORE = Path(__file__).resolve().parents[2] / "src" / "mayinsa" / "core"


def _calls(predicate, folder: Path = CORE) -> list[tuple[str, str]]:
    """(file, enclosing function) of every call in the core matching ``predicate``."""
    found = []
    for path in sorted(folder.glob("*.py")):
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


def _of(module: str, node: ast.Call, name: str) -> bool:
    return _method(node, name) and isinstance(node.func.value, ast.Name) and (
        node.func.value.id == module)


def _function(node: ast.Call, name: str) -> bool:
    return isinstance(node.func, ast.Name) and node.func.id == name


def test_only_merge_link_creates_a_merge():
    def merge_link(node):
        return _method(node, "add_link") and any(
            isinstance(a, ast.Constant) and a.value == "merged_into" for a in node.args)
    assert _calls(merge_link) == [("versions.py", "merge_link")]
    # and it re-points what was merged into the source
    assert _calls(lambda n: _method(n, "repoint_merges")) == [("versions.py", "merge_link")]


def test_only_purge_item_purges():
    assert _calls(lambda n: _function(n, "_purge")) == [("forgetting.py", "purge_item")]
    assert _calls(lambda n: _method(n, "delete_memory")) == [("forgetting.py", "_purge")]


def test_only_an_import_writes_rows_as_given():
    """The restore methods write ids, item numbers, times and links exactly as a file
    says, past every rule the write path keeps (merges, numbering, dedup). Only the
    import may call them, after checking the whole file (transfer.parse)."""
    restores = ("restore_project", "restore_niche", "restore_type", "restore_versions",
                "set_successors", "restore_links", "lock_project")
    # (import_'s locks sit in its retried once(); a walk of import_ meets them too)
    assert _calls(lambda n: any(_method(n, m) for m in restores)) == [
        ("transfer.py", "_restore"), ("transfer.py", "import_"), ("transfer.py", "once"),
        ("transfer_areas.py", "restore_niches")]


def test_only_audit_decline_logs_decline_proposal():
    def decline_audit(node):
        return _method(node, "audit") and any(
            isinstance(a, ast.Constant) and a.value == "decline_proposal" for a in node.args)
    assert _calls(decline_audit) == [("versions.py", "audit_decline")]


def test_only_agent_keys_writes_fg_agent_keys():
    """Per-agent key minting, hashing, auditing, and revocation live solely in
    core/agent_keys.py so no other module can bypass hashing or audit logging. The count of
    connected apps and the clean-up of a deleted account's log only read."""
    def touches_table(node):
        return _method(node, "execute") and any(
            isinstance(sub, ast.Constant) and isinstance(sub.value, str)
            and "fg_agent_keys" in sub.value
            for a in node.args for sub in ast.walk(a)
        )
    assert _calls(touches_table) == [
        ("account_end.py", "_scrub_log"),
        ("agent_keys.py", "_touch_last_seen"),
        ("agent_keys.py", "authenticate"),
        ("agent_keys.py", "create_key"),
        ("agent_keys.py", "list_keys"),
        ("agent_keys.py", "revoke_all"),
        ("agent_keys.py", "revoke_key"),
        ("agent_keys.py", "whose_was"),
        ("workspaces.py", "connections"),
    ]


def test_an_extension_hears_of_every_item_that_goes():
    """What an extension keeps about an item must follow it: merged into another, forgotten or
    erased, so nothing of its own points at an item that is gone."""
    assert _calls(lambda n: _method(n, "item_withdrawn")) == [
        ("forgetting.py", "forget"), ("versions.py", "merge_link")]
    assert _calls(lambda n: _method(n, "items_erased")) == [("forgetting.py", "purge_item")]


def test_only_auth_and_key_bookkeeping_bypass_tenant_rls():
    """Only accounts, OAuth state, workspaces, agent-key bookkeeping, the server's own counts and
    the end of a record's 30 days may call system_tx/system_cursor
    without tenant RLS switching; every core tenant module must stay RLS-bound."""
    def sys_db(node):
        return (
            _function(node, "system_tx")
            or _function(node, "system_cursor")
            or (_method(node, "system_tx") or _method(node, "system_cursor"))
        )

    assert _calls(sys_db) == [
        ("account_end.py", "erase"),
        ("account_mail.py", "issue_token"),
        ("account_mail.py", "may_mail_a_link"),
        ("accounts.py", "_increment_failed_attempts"),
        ("accounts.py", "authenticate"),
        ("accounts.py", "confirm"),
        ("accounts.py", "confirm_email"),
        ("accounts.py", "consume_reset_token"),
        ("accounts.py", "create_user"),
        ("accounts.py", "drop_password"),
        ("accounts.py", "get_user"),
        ("accounts.py", "get_user_by_email"),
        ("accounts.py", "has_password"),
        ("accounts.py", "list_users"),
        ("accounts.py", "open_account"),
        ("accounts.py", "operator_id"),
        ("accounts.py", "peek_token"),
        ("accounts.py", "require_password"),
        ("accounts.py", "set_active"),
        ("accounts.py", "set_password"),
        ("agent_keys.py", "_touch_last_seen"),
        ("agent_keys.py", "authenticate"),
        ("agent_keys.py", "create_key"),
        ("agent_keys.py", "whose_was"),
        ("faults.py", "_write"),
        ("faults.py", "by_hour"),
        ("faults.py", "recent"),
        ("oauth_state.py", "__len__"),
        ("oauth_state.py", "__setitem__"),
        ("oauth_state.py", "approve"),
        ("oauth_state.py", "approved"),
        ("oauth_state.py", "end_if_stolen"),
        ("oauth_state.py", "evict_oldest"),
        ("oauth_state.py", "get"),
        ("oauth_state.py", "list_connections"),
        ("oauth_state.py", "pop"),
        ("oauth_state.py", "renew_again"),
        ("oauth_state.py", "revoke_connection"),
        ("oauth_state.py", "rotate_refresh"),
        ("oauth_state.py", "sweep"),
        ("oauth_state.py", "use_code"),
        ("timings.py", "_write"),
        ("timings.py", "by_hour"),
        ("timings.py", "slowest"),
        ("tool_calls.py", "_add"),
        ("tool_calls.py", "since"),
        ("workspaces.py", "operating"),
        ("workspaces.py", "personal_id"),
        ("workspaces.py", "set_time_zone"),
        ("workspaces.py", "time_zone"),
        ("workspaces.py", "usage"),
    ]
