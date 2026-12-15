"""Rules saved without their key stop replacing each other; wrongly hidden ones return.

Before this release a canonical (rule) write that omitted its type's key fell back to a
hidden per-type subject, so each keyless write superseded the previous keyless write of
that type even when the two were unrelated: live decisions disappeared from every pack.
The write path no longer does that (``dedup.derive_subject``). This repairs the rows
written before:

1. A version link between two rows that both carry the hidden subject was never a
   deliberate replacement (nobody chose that key), so it is cut, unless it was an
   explicit edit (``update()``), which keeps its link. So is the one such replacement the
   previous build can still make while 0010 applies (see forward).
2. Each row cut loose starts its own item; any later versions it has (e.g. an edit that
   added the key) stay with it.
3. A row no longer replaced comes back live, unless its fact is already live elsewhere
   in the project (an agent often re-saved it under a proper key). Then it stays in
   history, linked ``merged_into`` that live item. Newest first, so the newest wording
   is the one that stays live.

No row keeps the hidden subject (it is cleared before any row returns, since two live
rows may not share a canonical key).

Nothing is deleted, and every change is in the audit log (actor ``system:post-deploy``).
"""

from __future__ import annotations

from typing import Any

from ...core.trigram import similarity

ID = "2026_10_05_unshare_keyless_rules"
TITLE = "Keyless rules stop replacing each other; wrongly hidden rules return"

# The hidden subject the old write path gave every keyless canonical write.
_LEGACY_SUBJECT = "__singleton__"
# Trigram floor of a reworded restatement of the same fact (calibrated on generated
# corpora: distinct ideas <= 0.59, rewordings 0.61-0.74). Frozen here so this
# migration means the same thing whenever it runs.
_SAME_FACT = 0.60
_ACTOR = "system:post-deploy"


def precondition(ctx) -> str | None:
    if not ctx.column_exists("fg_memories", "item_no") or not ctx.table_exists("fg_links"):
        return "schema 0010_item_model is not applied yet"
    return None


def _audit(ctx, memory_id: str, action: str, detail: dict[str, Any]) -> None:
    from psycopg.types.json import Json

    ctx.execute("INSERT INTO fg_audit_log (memory_id, action, actor, detail) VALUES (%s, %s, %s, %s)",
                (memory_id, action, _ACTOR, Json({"migration": ID, **detail})))


def _new_item_no(ctx, project_id: str) -> int:
    return ctx.fetch_one(
        "UPDATE fg_projects SET next_item_no = next_item_no + 1 WHERE id = %s "
        "RETURNING next_item_no - 1 AS n", (project_id,))["n"]


def forward(ctx) -> str:
    legacy = ctx.fetch_all(
        "SELECT id::text AS id, project_id::text AS project_id, type_id::text AS type_id, "
        "superseded_by_id::text AS next_id, item_no, content, external_id, dedup_hash, "
        "expired_at IS NULL AS live, recorded_at "
        "FROM fg_memories WHERE subject = %s ORDER BY recorded_at DESC, id FOR UPDATE",
        (_LEGACY_SUBJECT,))
    if not legacy:
        return "no rules share the hidden key"
    # Successors that were never a deliberate replacement: another hidden-key row, or a
    # keyless rule the previous build wrote after 0010 (its trigger strips the hidden key,
    # and only that build leaves origin at the 'import' default; it still serves while
    # 0010 applies, so it can replace one hidden-key row that way). Excluded: the previous
    # build's update(), a deliberate edit that kept the hidden key. It always wrote source
    # 'api', kept the niche and external id, and merged the metadata, so its link stays.
    # (A keyless remember over the HTTP API looks the same and stays linked too: the safe
    # side, since its text is live either way.) Successors are locked with their parents.
    accidental = {r["id"] for r in ctx.fetch_all(
        """
        SELECT c.id::text AS id
        FROM fg_memories c JOIN fg_memories p ON p.id = c.supersedes_id
        WHERE p.subject = %(legacy)s
          AND (c.subject = %(legacy)s OR (c.subject IS NULL AND c.origin = 'import'))
          AND NOT (coalesce(c.source, '') = 'api'
                   AND c.niche_id IS NOT DISTINCT FROM p.niche_id
                   AND c.external_id IS NOT DISTINCT FROM p.external_id
                   AND c.metadata @> p.metadata)
        FOR UPDATE OF c
        """, {"legacy": _LEGACY_SUBJECT})}

    # 1 + 2: cut accidental links; the cut-off row starts a new item with its tail.
    parents = [r for r in legacy if r["next_id"] in accidental]
    for p in reversed(parents):  # oldest first, so new numbers follow time
        child = p["next_id"]
        ctx.execute("UPDATE fg_memories SET superseded_by_id = NULL, valid_to = NULL, "
                    "updated_at = now() WHERE id = %s", (p["id"],))
        ctx.execute("UPDATE fg_memories SET supersedes_id = NULL, updated_at = now() "
                    "WHERE id = %s", (child,))
        n = _new_item_no(ctx, p["project_id"])
        ctx.execute("""
            WITH RECURSIVE tail AS (
                SELECT id FROM fg_memories WHERE id = %(child)s
                UNION ALL
                SELECT m.id FROM fg_memories m JOIN tail ON m.supersedes_id = tail.id
            )
            UPDATE fg_memories SET item_no = %(n)s WHERE id IN (SELECT id FROM tail)
            """, {"child": child, "n": n})
        _audit(ctx, child, "unlink", {"was_version_of": p["id"], "item_no": n})

    # A keyless rule is simply unkeyed. Cleared before step 3: two live rows may not
    # share a canonical key.
    for r in legacy:
        _audit(ctx, r["id"], "unkey", {"subject": _LEGACY_SUBJECT})
    cleared = ctx.execute("UPDATE fg_memories SET subject = NULL WHERE subject = %s", (_LEGACY_SUBJECT,))

    # 3: each row no longer replaced returns, unless its fact is already live.
    restored = linked = 0
    for p in parents:
        # Step 2 may have renumbered this row (it can be both a cut-off child and a
        # parent), so read its number now, not from the snapshot above.
        item_no = ctx.fetch_one("SELECT item_no FROM fg_memories WHERE id = %s", (p["id"],))["item_no"]
        live = ctx.fetch_all(
            "SELECT id::text AS id, item_no, content, type_id::text AS type_id, external_id "
            "FROM fg_memories WHERE project_id = %s AND expired_at IS NULL AND id <> %s",
            (p["project_id"], p["id"]))
        best = max(((similarity(p["content"], o["content"]), o) for o in live),
                   key=lambda x: x[0], default=(0.0, None))
        same_ext = p["external_id"] and any(
            o["type_id"] == p["type_id"] and o["external_id"] == p["external_id"] for o in live)
        hash_taken = ctx.fetch_one(
            "SELECT 1 AS x FROM fg_memories WHERE dedup_hash = %s AND expired_at IS NULL",
            (p["dedup_hash"],))
        if best[0] >= _SAME_FACT or same_ext or hash_taken:
            target = best[1] if best[0] >= _SAME_FACT else None
            if target and target["item_no"] != item_no:
                ctx.execute(
                    "INSERT INTO fg_links (project_id, from_item, to_item, kind, created_by) "
                    "VALUES (%s, %s, %s, 'merged_into', %s) ON CONFLICT DO NOTHING",
                    (p["project_id"], item_no, target["item_no"], _ACTOR))
            _audit(ctx, p["id"], "link_live_copy",
                   {"item_no": item_no, "live_copy": target and target["id"],
                    "similarity": round(best[0], 4)})
            linked += 1
            continue
        ctx.execute("UPDATE fg_memories SET expired_at = NULL, valid_to = NULL, tier = 'active', "
                    "updated_at = now() WHERE id = %s", (p["id"],))
        _audit(ctx, p["id"], "restore", {"item_no": item_no, "best_live_similarity": round(best[0], 4)})
        restored += 1

    return (f"{len(parents)} accidental replacements undone: {restored} rules live again, "
            f"{linked} linked to their live copy; {cleared} rows unkeyed")


def verify(ctx) -> None:
    left = ctx.fetch_one("SELECT count(*) AS n FROM fg_memories WHERE subject = %s", (_LEGACY_SUBJECT,))["n"]
    if left:
        raise ValueError(f"{left} rows still carry the hidden key")
    replaced_live = ctx.fetch_one(
        "SELECT count(*) AS n FROM fg_memories WHERE expired_at IS NULL AND superseded_by_id IS NOT NULL")["n"]
    if replaced_live:
        raise ValueError(f"{replaced_live} live rows still name a successor")
    split = ctx.fetch_one(
        "SELECT count(*) AS n FROM fg_memories c JOIN fg_memories p ON p.id = c.supersedes_id "
        "WHERE p.item_no <> c.item_no")["n"]
    if split:
        raise ValueError(f"{split} version links join different item numbers")
    # Only the links this repair wrote: once the product runs, merging and then
    # forgetting an item legitimately leaves a merged_into link to a dead item, and a
    # retried run must not fail on what users did since.
    bad_links = ctx.fetch_one(
        """SELECT count(*) AS n FROM fg_links l
           WHERE l.kind = 'merged_into' AND l.created_by = %s AND (
               EXISTS (SELECT 1 FROM fg_memories m WHERE m.project_id = l.project_id
                       AND m.item_no = l.from_item AND m.expired_at IS NULL)
            OR NOT EXISTS (SELECT 1 FROM fg_memories m WHERE m.project_id = l.project_id
                           AND m.item_no = l.to_item AND m.expired_at IS NULL))""",
        (_ACTOR,))["n"]
    if bad_links:
        raise ValueError(f"{bad_links} merged_into links start at a live item or end at none")
    behind = ctx.fetch_one(
        "SELECT count(*) AS n FROM fg_projects p WHERE next_item_no <= "
        "coalesce((SELECT max(item_no) FROM fg_memories m WHERE m.project_id = p.id), 0)")["n"]
    if behind:
        raise ValueError(f"{behind} project counters are behind their highest item number")
