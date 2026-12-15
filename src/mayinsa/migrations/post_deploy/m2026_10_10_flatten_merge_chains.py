"""Every merge points straight at the item it ended in.

A merge keeps the merged item's text as the target's history, and forgetting or
purging the target takes that text with it. Both rely on one rule: a ``merged_into``
link points at the final item, never at another merged item. Merging re-pointed what
was merged into the source, but confirming a proposal (the user restating an agent's
proposal, which merges it into the rule it was proposed against) did not, so an item
merged into a proposal kept pointing at the proposal: its text dropped out of the
rule's history, and a hard delete of the rule left it behind. The write path is fixed
in this release; this re-points any link such a confirmation left behind.

Only ``merged_into`` links whose target was itself merged are changed, and each points
at that target's own target, repeated until every link ends at an item that was not
merged. Each move is audited (``repoint_merge``, actor ``system:post-deploy``) on the
merged item's last version. Nothing else is touched, so the migration means the same
whenever it runs.
"""

from __future__ import annotations

import json

ID ="2026_10_10_flatten_merge_chains"
TITLE = "Every merge points straight at the item it ended in"

# A merge chain needs a confirmed proposal for every hop; a few hops are the most
# real data can hold. Past this many passes something is wrong, and verify says so.
_MAX_PASSES = 50

_CHAINED = """
    SELECT a.project_id, a.from_item, a.to_item, b.to_item AS final
    FROM fg_links a
    JOIN fg_links b ON b.project_id = a.project_id AND b.from_item = a.to_item
                   AND b.kind = 'merged_into'
    WHERE a.kind = 'merged_into'
    ORDER BY a.project_id, a.from_item, a.to_item
"""


def precondition(ctx) -> str | None:
    if not ctx.table_exists("fg_links"):
        return "schema 0010_item_model is not applied yet"
    return None


def forward(ctx) -> str:
    moved = 0
    for _ in range(_MAX_PASSES):
        rows = ctx.fetch_all(_CHAINED)
        if not rows:
            break
        for r in rows:
            key = {"p": r["project_id"], "f": r["from_item"], "t": r["to_item"],
                   "n": r["final"]}
            # The same move repoint_merges makes when a merge happens: keep the link's
            # author and time, point it one hop further, drop the old one.
            ctx.execute(
                "INSERT INTO fg_links (project_id, from_item, to_item, kind, created_by, "
                "created_at) SELECT project_id, from_item, %(n)s, kind, created_by, created_at "
                "FROM fg_links WHERE project_id = %(p)s AND from_item = %(f)s "
                "AND to_item = %(t)s AND kind = 'merged_into' AND from_item <> %(n)s "
                "ON CONFLICT DO NOTHING", key)
            ctx.execute("DELETE FROM fg_links WHERE project_id = %(p)s AND from_item = %(f)s "
                        "AND to_item = %(t)s AND kind = 'merged_into'", key)
            # audited on the merged item's last version, like every repair's change
            ctx.execute(
                "INSERT INTO fg_audit_log (memory_id, action, actor, detail) "
                "SELECT id, 'repoint_merge', 'system:post-deploy', %(d)s::jsonb "
                "FROM fg_memories WHERE project_id = %(p)s AND item_no = %(f)s "
                "ORDER BY recorded_at DESC, id DESC LIMIT 1",
                {**key, "d": json.dumps({"item_no": r["from_item"], "was_into": r["to_item"],
                                         "now_into": r["final"], "migration": ID})})
            moved += 1
    return f"{moved} merge link(s) re-pointed at the item they ended in"


def verify(ctx) -> None:
    left = ctx.fetch_all(_CHAINED)
    if left:
        raise AssertionError(f"merge links still point at a merged item: {left[:10]}")
