"""Taking back a delete: a forgotten item lives again, under its own number."""

from __future__ import annotations

from .. import identity
from ..models_writes import RememberResult, WriteStatus
from ..store import Row, Store, WriteTx, get_store
from . import keys, limits, refs, taxonomy, versions
from .errors import InvalidInput

# Everything a version carries that somebody could have written.
_CARRIED = ("project_id", "niche_id", "type_id", "subject", "content", "metadata", "dedup_hash",
            "external_id", "source", "title", "body", "fields", "status", "origin",
            "check_on", "said")


def refuse_a_twin(tx: WriteTx, last: Row) -> None:
    """The same thing may have been saved again since: two live copies would then disagree."""
    twin = (tx.live_id_by_hash(last["dedup_hash"])
            or keys.taken(tx, last["type_id"], last["subject"], last["niche_id"])
            or (last["external_id"] and tx.live_id_by_external_id(
                last["project_id"], last["type_id"], last["external_id"])))
    if twin:
        raise InvalidInput("The same thing was saved again since, so this one stays deleted.")


def reinstate(item: str, *, project: str, actor: str | None = None) -> RememberResult:
    """Undo ``forget``: the item's last version is written again as its newest one, so what
    was forgotten stays visible in its history. An item merged into another is not
    forgotten, and one that is still there is left as it is."""
    store = get_store()
    return versions.with_retries(store, lambda: _once(store, item, project, actor))


def _once(store: Store, item: str, project: str, actor: str | None) -> RememberResult:
    with store.write() as tx:
        project_id = taxonomy.require_project_row(tx, project)["id"]
        loc = refs.locate(tx, item, project_id=project_id)
        head = refs.lock_head(tx, loc.project_id, loc.item_no, loc.label)
        if head:
            return RememberResult(status=WriteStatus.deduped, id=head["id"], item=loc.label)
        into = tx.link_target(loc.project_id, loc.item_no, "merged_into")
        versions = tx.item_versions(loc.project_id, loc.item_no)
        if into is not None or not versions:
            raise refs.gone(tx, loc)
        last = versions[-1]
        refuse_a_twin(tx, last)
        limits.room_for_memories(tx)
        caller = identity.current()
        new = tx.supersede(last["id"], **{k: last[k] for k in _CARRIED},
                           created_by=actor or last["created_by"],
                           client=caller.client if caller else None,
                           agent=caller.agent if caller else None)
        tx.audit(new["id"], "reinstate", actor, {"forgotten": last["id"]})
    return RememberResult(status=WriteStatus.updated, id=new["id"], item=loc.label,
                          superseded_id=last["id"])
