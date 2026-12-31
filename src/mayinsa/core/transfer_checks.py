"""What the records of one project in an export have to keep to: the store's constraints and the
core's rules, checked before a write, so a malformed file is refused in words."""

from __future__ import annotations

from dataclasses import dataclass, field

from .. import extensions
from ..store import Row
from . import dedup, kinds
from .errors import InvalidInput, Rejected


@dataclass
class ProjectRecords:
    row: Row
    line: int
    niches: dict[str, Row] = field(default_factory=dict)
    types: dict[str, Row] = field(default_factory=dict)
    versions: list[Row] = field(default_factory=list)
    links: list[Row] = field(default_factory=list)
    added: dict[str, list[Row]] = field(default_factory=dict)  # an extension's, by kind


def refuse(line: int, message: str) -> InvalidInput:
    return InvalidInput(f"line {line}: {message}; nothing was imported")


def check_project(p: ProjectRecords) -> None:
    by_id = {v["id"]: v for v in p.versions}
    live: dict[int, Row] = {}
    unique: dict[tuple, int] = {}
    for t in p.types.values():
        _check_type(t)
    for v in p.versions:
        _check_version(p, v, by_id)
        if v["expired_at"] is None:
            if v["item_no"] in live:
                raise refuse(v["line"], f"version {v['id']}: item #{v['item_no']} already has a "
                                        "live version")
            live[v["item_no"]] = v
            _check_unique_live(v, p.types[v["type"]], unique)
    version_order(p)  # refuses a version chain that loops
    numbers = {v["item_no"] for v in p.versions}
    for each in extensions.installed():
        for line, wrong in each.records.problems(p.row, p.added, numbers, set(p.niches)):
            raise refuse(line, wrong)
    _check_links(p, live)


def _check_version(p: ProjectRecords, v: Row, by_id: dict[str, Row]) -> None:
    """One version by itself, and what it names in its project."""
    slug, limit = p.row["slug"], p.row["next_item_no"]
    where = f"version {v['id']}"
    t = p.types.get(v["type"])
    if t is None:
        raise refuse(v["line"], f"{where}: {slug!r} has no type {v['type']!r}")
    _check_fields(v, t)
    if v["niche"] is not None and v["niche"] not in p.niches:
        raise refuse(v["line"], f"{where}: {slug!r} has no area {v['niche']!r}")
    if v["item_no"] >= limit:
        raise refuse(v["line"], f"{where}: item #{v['item_no']} is not below the "
                                f"project's next item number ({limit})")
    allowed = kinds.STATUSES.get(t["kind"])
    if allowed and v["status"] not in allowed:
        raise refuse(v["line"], f"{where}: status {v['status']!r} isn't one a "
                                f"{t['kind']} has ({', '.join(allowed)})")
    if not allowed and v["status"] is not None:
        raise refuse(v["line"], f"{where}: {t['kind']}s have no status")
    for pointer in ("supersedes_id", "superseded_by_id"):
        other = by_id.get(v[pointer]) if v[pointer] else None
        if v[pointer] and (other is None or other["item_no"] != v["item_no"]):
            raise refuse(v["line"], f"{where}: {pointer} names no other version of "
                                    f"item #{v['item_no']} in {slug!r}")


def _check_links(p: ProjectRecords, live: dict[int, Row]) -> None:
    """Links name items there are, once each, and merges stay flat."""
    limit = p.row["next_item_no"]
    merged: dict[int, tuple[int, int]] = {}  # item -> (the item it went into, the line)
    seen: set[tuple[int, int, str]] = set()
    for link in p.links:
        key = (link["from_item"], link["to_item"], link["kind"])
        if key in seen:
            raise refuse(link["line"], f"link #{key[0]} -> #{key[1]} ({key[2]}) appears twice")
        seen.add(key)
        if link["from_item"] == link["to_item"]:
            raise refuse(link["line"], "a link from an item to itself")
        if max(link["from_item"], link["to_item"]) >= limit:
            raise refuse(link["line"], f"link names an item number not below {limit}")
        if link["kind"] == "merged_into":
            if link["from_item"] in live:
                raise refuse(link["line"], f"#{link['from_item']} is merged into "
                                           f"#{link['to_item']} but still has a live version")
            if link["from_item"] in merged:
                raise refuse(link["line"], f"#{link['from_item']} is merged into both "
                                           f"#{merged[link['from_item']][0]} and "
                                           f"#{link['to_item']}")
            merged[link["from_item"]] = (link["to_item"], link["line"])
    for source, (target, line) in merged.items():
        if target in merged:  # merges point straight at the final item (versions.merge_link)
            raise refuse(line, f"#{source} is merged into #{target}, which is itself "
                               f"merged into #{merged[target][0]}")


def _check_type(t: Row) -> None:
    """The parts of a type's content_schema the core reads: dedup keys (identity of a
    structured entry) and typed fields (score ranges); a malformed one would break
    every write and listing of the type."""
    schema = t["content_schema"] or {}
    keys = schema.get("dedup_keys")
    if keys is not None and (not isinstance(keys, list)
                             or not all(isinstance(k, str) and k.strip() for k in keys)):
        raise refuse(t["line"], f"type {t['slug']!r}: content_schema.dedup_keys must be a "
                                "list of metadata field names")
    try:
        kinds.check_field_schema(schema, declaring=False)  # a store's own, as reads take it
    except Rejected as e:
        raise refuse(t["line"], f"type {t['slug']!r}: {e}") from None


def _check_fields(v: Row, t: Row) -> None:
    """Scores within the type's ranges (ROI divides by effort), and when they were set."""
    scores = {k: x for k, x in v["fields"].items() if k != "scored_at"}
    scored_at = v["fields"].get("scored_at")
    try:
        if any(x is None for x in scores.values()):
            raise Rejected("a field without a value")
        kinds.check_fields(scores, t["content_schema"])
    except Rejected as e:
        raise refuse(v["line"], f"version {v['id']}: fields: {e}") from None
    if scored_at is not None and not isinstance(scored_at, str):
        raise refuse(v["line"], f"version {v['id']}: fields: scored_at must be a time")


def _check_unique_live(v: Row, t: Row, seen: dict[tuple, int]) -> None:
    """What the store keeps unique among live versions: one per key (subject) in an area of a
    type, one per external id in a type, and one per exact entry (the dedup hash: the same type,
    niche and text or ledger key; recomputed on import with this release's rules)."""
    basis, _ = dedup.derive_dedup_basis(t["content_schema"], v["metadata"], v["content"])
    entry = (v["niche"], dedup.normalize_for_hash(basis))
    for kind, key, where in (("key", v["subject"], v["niche"]),
                             ("external id", v["external_id"], None), ("entry", entry, None)):
        if key is None:
            continue
        other = seen.setdefault((kind, v["type"], key, where), v["item_no"])
        if other != v["item_no"]:
            said = "" if kind == "entry" else f" {key!r}"
            raise refuse(v["line"], f"version {v['id']}: items #{other} and #{v['item_no']} "
                                    f"of type {v['type']!r} are both live with the same "
                                    f"{kind}{said} (this release keeps one live per {kind}): "
                                    "merge one into the other where the file came from, and "
                                    "export again")


def version_order(p: ProjectRecords) -> list[Row]:
    """Versions with every predecessor before its successors (a successor references
    it), otherwise in item, save-time and id order. A version has one predecessor, so
    walking down from the first versions reaches each once; one never reached is in a
    loop."""
    ordered = sorted(p.versions, key=lambda v: (v["item_no"], v["recorded_at"], v["id"]))
    successors: dict[str, list[Row]] = {}
    for v in ordered:
        if v["supersedes_id"]:
            successors.setdefault(v["supersedes_id"], []).append(v)
    order: list[Row] = []
    stack = [v for v in reversed(ordered) if not v["supersedes_id"]]
    while stack:
        v = stack.pop()
        order.append(v)
        stack.extend(reversed(successors.get(v["id"], [])))
    if len(order) != len(ordered):
        reached = {v["id"] for v in order}
        stuck = next(v for v in ordered if v["id"] not in reached)
        raise refuse(stuck["line"], f"the versions of item #{stuck['item_no']} in "
                                    f"{p.row['slug']!r} supersede each other in a loop")
    return order
