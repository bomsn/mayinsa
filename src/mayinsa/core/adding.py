"""A new item, and what a write that found one adds to it: the two ends of ``remember``."""

from __future__ import annotations

from typing import Any

from ..config import Settings
from ..extensions import Saved
from ..models_writes import RememberResult, SimilarItem, WriteNote, WriteStatus
from ..store import WriteTx
from . import dedup, kinds, limits, merge, refs, versions


def says_more(old: dict, metadata: dict[str, Any], version: dict, body: str | None,
              fields: dict[str, Any], status: str | None, check_on: str | None) -> bool:
    """A duplicate write that carries new metadata, a new body, scores or status is a new
    version of the same item, not a no-op: dropping it would lose what the caller added."""
    return ((bool(metadata) and versions.patched(old["metadata"], metadata) != old["metadata"])
            or any(version[c] is not None and version[c] != old[c] for c in ("title", "said"))
            or (body is not None and body != old["body"])
            or (bool(fields) and kinds.merge_fields(old["fields"], fields) != old["fields"])
            or (status is not None and status != old["status"])
            or check_on != old["check_on"])


def new_item(tx: WriteTx, settings: Settings, type_row: dict, version: dict, path: str | None, *,
             kind: str, status: str | None, body: str | None, fields: dict[str, Any],
             is_keyed: bool, notes: list[WriteNote], relates_to: int | None = None,
             ) -> RememberResult:
    """Insert a new item and point at existing items that restate it."""
    near = []
    if kind in ("rule", "item", "note"):
        # Above the auto-dedup threshold a log write in the same niche with the same figures
        # would have been deduped (similar_items still lists the rest); canonical and keyed
        # types never near-dedup. Looked up before the lock that other writes wait for.
        ceiling = (settings.neardup_threshold
                   if type_row["merge_mode"] == "log" and not is_keyed else 1.01)
        near = merge.similar_items(
            tx.similar_candidates(version["project_id"], version["type_id"], version["content"],
                                  merge.NEAR_DUP_CANDIDATES), version["content"],
            floor=settings.similar_threshold, ceiling=ceiling, niche_id=version["niche_id"])
    limits.room_for_memories(tx)
    status = status or kinds.default_status(kind, version["origin"])
    if kind == "rule" and status == "proposed":
        notes = versions.write_notes(versions.PROPOSED, *notes)
    notes = versions.write_notes(
        *notes, *versions.advice(type_row, {**version, "body": body, "status": status}))
    new = tx.insert_memory(**version, body=body, fields=kinds.merge_fields({}, fields),
                           status=status)
    if relates_to is not None:
        tx.add_link(version["project_id"], new["item_no"], relates_to, "relates",
                    version["created_by"])
    similar: list[SimilarItem] = []
    for cand, score in near:
        tx.add_link(version["project_id"], new["item_no"], cand["item_no"], "possible_dup",
                    version["created_by"])
        similar.append(SimilarItem(
            item=refs.render(cand["item_no"]), summary=cand["content"], origin=cand["origin"],
            saved_at=cand["saved_at"], client=cand["client"], agent=cand["agent"],
            similarity=round(score, 4)))
    result = RememberResult(status=WriteStatus.stored, id=new["id"],
                            item=refs.render(new["item_no"]), similar=similar, notes=notes)
    return versions.with_more(tx, result, Saved(
        {**version, "item_no": new["item_no"], "body": body, "status": status}, type_row, path,
        newly_in_force=kind == "rule" and status == "active",
        similar=tuple(c["item_no"] for c, _ in near)))


def beside(tx: WriteTx, settings: Settings, type_row: dict, rule: dict, version: dict, *,
           basis: str, metadata: dict[str, Any], body: str | None, fields: dict[str, Any],
           is_keyed: bool) -> RememberResult:
    """An agent's different rule for a key the user's own rule holds waits beside it, in
    that rule's scope: project-wide packs then surface it and confirming it there finds it.
    Proposing the same thing again adds to the proposal already waiting."""
    niche_id = rule["niche_id"]
    d_hash = dedup.compute_dedup_hash(rule["project_id"], type_row["id"], niche_id, basis)
    existing_id = tx.live_id_by_hash(d_hash)
    if not existing_id:
        ref = refs.render(rule["item_no"])
        note = (f"kept as a suggested rule beside {ref}, which the user set; that rule stays in force "
                "until the user confirms the change" if rule["status"] == "active" else
                f"kept as a separate suggested rule; {ref} stays retired")
        return new_item(tx, settings, type_row,
                       {**version, "niche_id": niche_id, "dedup_hash": d_hash, "subject": None,
                        "external_id": None}, None, kind="rule", status=None, body=body, fields=fields,
                       is_keyed=is_keyed, relates_to=rule["item_no"], notes=versions.write_notes(note))
    existing = tx.lock_live(existing_id)
    if not existing:
        raise versions.Raced(existing_id)
    ref = refs.render(existing["item_no"])
    if not says_more(existing, metadata, version, body, fields, None,
                             version["check_on"] or existing["check_on"]):
        tx.bump_salience(existing["id"])
        return RememberResult(status=WriteStatus.deduped, id=existing["id"], item=ref)
    if existing["status"] != "proposed":
        if existing["origin"] == "agent":
            return versions.rejected(f"identical entry {ref} is already live; update or merge "
                                     "that one instead")
        return versions.rejected(versions.not_yours(ref, existing["status"], "change it"))
    merged = versions.patched(existing["metadata"], metadata)
    too_large = versions.meta_too_large(merged, settings) or versions.carried_problem(merged)
    if too_large:
        return versions.rejected(too_large)
    new_basis, _ = dedup.derive_dedup_basis(type_row["content_schema"], merged,
                                            version["content"])
    fuller = {
        **version, "niche_id": existing["niche_id"], "subject": existing["subject"],
        "metadata": merged, "external_id": version["external_id"] or existing["external_id"],
        "dedup_hash": dedup.compute_dedup_hash(rule["project_id"], type_row["id"],
                                               existing["niche_id"], new_basis),
        "title": versions.kept_title(version["title"], version["content"], existing),
        "body": body if body is not None else existing["body"],
        "fields": kinds.merge_fields(existing["fields"], fields), "status": existing["status"],
        "check_on": version["check_on"] or existing["check_on"],
        "said": version["said"] or existing["said"],
    }
    clash = versions.identity_clash(tx, existing, fuller)
    if clash:
        return versions.rejected(clash)
    new = tx.supersede(existing["id"], **fuller)
    result = RememberResult(status=WriteStatus.updated, id=new["id"], item=ref,
                            superseded_id=existing["id"],
                            notes=versions.write_notes(
                                versions.PROPOSED, *versions.advice(type_row, fuller, existing)))
    return versions.with_more(tx, result, Saved(
        {**fuller, "item_no": existing["item_no"]}, type_row,
        tx.niche_path(existing["niche_id"]) if existing["niche_id"] else None, existing))
