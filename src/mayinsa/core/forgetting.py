"""Withdrawing an item: out of every pack and list with its history kept, or erased for good."""

from __future__ import annotations

from typing import Any

from .. import extensions, identity
from ..config import get_settings
from ..store import WriteTx, get_store
from . import refs, taxonomy, trigram


def _purge(tx: WriteTx, project_id: str, item_no: int, actor: str | None,
           why: dict[str, Any] | None = None) -> int:
    """Hard-delete every version of an item, each audited (append-only) first."""
    ids = tx.item_version_ids(project_id, item_no)
    for vid in ids:
        ref = tx.memory_ref(vid)
        tx.audit(vid, "delete", actor, {"project_id": project_id, "type_id": ref["type_id"],
                                        "item_no": item_no, **(why or {})})
    for vid in ids:
        tx.delete_memory(vid)
    return len(ids)


def purge_item(tx: WriteTx, project_id: str, item_no: int, actor: str | None,
                why: dict[str, Any]) -> int:
    """Hard-delete an item with everything merged into it (their text is its history),
    whatever state it is in, and the links of all of them. Every hard delete goes through
    here, so a secret saved by mistake can always be purged."""
    items = [item_no, *refs.merged_in(tx, project_id, item_no)]
    versions = sum(_purge(tx, project_id, n, actor, why) for n in items)
    tx.drop_links(project_id, items)
    for each in extensions.installed():
        each.items_erased(tx, project_id, items)
    trigram.forget_cached()  # nothing purged stays in this process's similarity caches
    return versions


def forget(item: str, *, project: str | None = None, force: bool = False,
           actor: str | None = None, reason: str | None = None) -> dict:
    """Withdraw an item: soft-invalidate its live version by default (history is kept,
    but no search shows it), or with ``force`` hard-delete every version of it.

    Items merged into it go with it: their text is part of its history. Forgetting an
    item that was itself merged into another cuts it out of that item's history (or,
    with ``force``, deletes it). An item already forgotten can still be hard-deleted.
    Hard delete is gated by ALLOW_HARD_DELETE and always writes an append-only audit
    row per version BEFORE the destructive DELETE. ``reason`` is kept in the audit trail.
    """
    caller = identity.current()
    actor = actor or (caller.actor if caller else None)
    purge = force and get_settings().allow_hard_delete
    note = (reason or "").replace("\x00", "").strip()[:500]
    why = {"note": note} if note else {}
    downgraded = {"hard_delete_disabled": True} if force and not purge else {}
    with get_store().write() as tx:
        project_id = taxonomy.require_project_row(tx, project)["id"] if project else None
        loc = refs.locate(tx, item, project_id=project_id)
        pid, n = loc.project_id, loc.item_no
        head = refs.lock_head(tx, pid, n, loc.label)
        followed_to = None
        if head:
            for each in extensions.installed():
                each.before_item_leaves(tx, head, "forget", actor)
            last = head["id"]
            if loc.named_version and loc.named_version != last:
                followed_to = loc.label
        else:
            # Merged into another item, or already forgotten. A soft forget kept the versions
            # as history, so a hard delete must still be able to purge them (a secret saved
            # by mistake); softly, only an item merged into another is left to cut out.
            versions = tx.item_version_ids(pid, n)
            into = tx.link_target(pid, n, "merged_into")
            if not versions or (into is None and not purge):
                raise refs.gone(tx, loc)
            last = versions[-1]
        done = {"id": last, "item": loc.label, "followed_to": followed_to}
        if purge:
            done |= {"deleted": True, "versions": purge_item(tx, pid, n, actor, why)}
        else:
            if head:
                tx.soft_forget(last)
                trail = {"reason": "hard_delete_disabled"} if downgraded else {}
            else:
                tx.unlink(pid, n, "merged_into")
                trail = {"unmerged_from": into, **downgraded}
            for each in extensions.installed():
                each.item_withdrawn(tx, pid, n, actor)
            tx.audit(last, "forget_soft", actor, {"project_id": pid, **trail, **why})
            done |= {"forgotten": True, **downgraded}
    return done
