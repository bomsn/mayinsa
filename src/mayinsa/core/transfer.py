"""Export and import: some or all of a store's projects as one JSONL file, and back.

This is how memory is backed up, moved between stores (a local SQLite file and a
Postgres server, either way: a local install moving to a hosted one, or back) and
restored. An import recreates the projects exactly: every version of every item (live,
superseded, merged, forgotten) with its id, item number, times and provenance, the
links between items, the niches and types with their definitions. A hard-deleted item
has no rows left, so no export carries it and no import brings it back; a forgotten
one comes back forgotten.

The file is one JSON object per line, each saying which ``record`` it is:
  - ``export`` first: the format and its version, the release that wrote it, and the
    data steps its store had applied;
  - for each project, in slug order: the ``project``, its ``niche``s and ``type``s (slug
    order), every ``version`` (item number, save time, id), its ``link``s, and what an
    installed extension keeps with it (``extensions.Records``);
  - ``end`` last, counting every record before it, so a file cut short (a copy that
    stopped) is refused, never half imported.
Every line is canonical JSON (sorted keys, UTF-8, times UTC with microseconds), so one
state is the same bytes whichever store holds it, and an export of an import is the
file that was imported.

Left out on purpose: the dedup hash (recomputed with the target's ids and this
release's rules), the search index and embeddings (the target's own), the audit log
(the store's operational trail: no read shows it, and its rows for purged items can
quote a reason about what was withdrawn), the post-deploy ledger (the target's own), and
the server's accounts, sessions, OAuth state and hosted per-agent keys
(``fg_agent_keys``).

A file can hold more than the target has a place for, when an extension wrote it that is
not installed here. It is refused, naming what that is, unless the caller says to leave it
out; then the report counts what stayed behind.

Into a store that already has a project of that name: one holding nothing (the
``global`` project every store starts with, or one created and never used) takes the
export's definition; one holding memories is refused unless ``replace``, which first
purges every item in it, each audited as a hard delete is. Item numbers are never
reassigned, so two histories are never mixed in one project.

Written by transfer_out, read and checked by transfer_in (each project by transfer_checks);
what is here puts it into a store.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime

from .. import extensions, identity
from ..config import get_settings
from ..store import ReadTx, Row, WriteTx, get_store
from . import dedup, slugs
from .errors import Conflict, InvalidInput, NotFound
from .transfer_areas import restore_niches
from .transfer_checks import ProjectRecords, version_order
from .transfer_in import Parsed, parse
from .transfer_out import (  # noqa: F401 - the writing half, reached through this module
    FORMAT,
    RECORDS,
    TIME_FORMAT,
    VERSION,
    Export,
    dumps,
    export,
    export_into,
    shipped_data_steps,
)


@dataclass
class ProjectReport:
    slug: str
    action: str  # created | filled (it existed, holding nothing) | replaced
    items: int
    versions: int
    links: int
    niches: int
    types: int
    added: dict[str, int] = field(default_factory=dict)  # an extension's records, by kind
    purged_items: int = 0  # replace: items the project held before
    kept: list[str] = field(default_factory=list)  # the target's types/niches the file lacks
    # Versions saved or touched later than this store's clock reads (the file came from a
    # store whose clock runs ahead): listings show them as changed since they began until
    # the clock passes them. Counted so the operator hears it, never silently.
    ahead: int = 0
    ahead_seconds: float = 0.0


@dataclass
class ImportReport:
    projects: list[ProjectReport]
    dry_run: bool
    release: str | None  # the release that wrote the file
    left_out: str = ""  # what the file holds beside, and was asked to be left out


@dataclass
class _Plan:
    source: ProjectRecords
    target: Row | None  # the target's project of that slug, if it has one
    holds: bool  # ... and it holds memories
    replace: bool  # ... which are purged first
    kept_niches: list[Row]  # the target's own niches and types the file lacks: recreated
    kept_types: list[Row]   # as they were, under the file's project
    held_items: int  # replace: items the project holds now (what the purge takes)

    @property
    def kept(self) -> list[str]:
        return sorted([f"type {t['slug']}" for t in self.kept_types]
                      + [f"area {n['slug']}" for n in self.kept_niches])


def import_(lines: Iterable[str], *, projects: list[str] | None = None,
            replace: bool = False, dry_run: bool = False, leave_out: bool = False,
            actor: str | None = None) -> ImportReport:
    """Import an export file's projects (``projects``: only those) in one transaction:
    every project in it, or none. ``dry_run`` checks the file and the store, writes
    nothing, and says what the import would do. ``leave_out``: go on without what this
    installation has no place for."""
    parsed = parse(lines, leave_out=leave_out)
    chosen = _choose(parsed, projects)
    store = get_store()
    if dry_run:
        with store.read() as tx:
            plans = _plans(tx, chosen, replace)
            now = tx.now()
        return _report(parsed, plans, dry_run=True, now=now, purged={
            pl.source.row["slug"]: pl.held_items for pl in plans if pl.replace})
    actor = actor or (identity.current().actor if identity.current() else None)

    def once() -> ImportReport:
        with store.write() as tx:
            for p in sorted(chosen, key=lambda p: p.row["slug"]):
                tx.lock_project(p.row["slug"])  # nothing joins a project while it is filled
            plans = _plans(tx, chosen, replace)
            purged: dict[str, int] = {}
            for plan in plans:
                if plan.replace:
                    slug = plan.source.row["slug"]
                    purged[slug] = _purge_project(tx, plan.target["id"], actor)
            _restore(tx, plans)
            now = tx.now()
        return _report(parsed, plans, dry_run=False, now=now, purged=purged)

    # A project the lock couldn't hold yet (it didn't exist) may be created by another
    # writer meanwhile: the import then meets its row and starts over, planning against
    # it (filling it, or refusing it in words), as every write retries a lost race.
    from .versions import with_retries

    try:
        return with_retries(store, once)
    except Conflict as e:
        raise Conflict("other writes kept changing the projects being imported; nothing "
                       "was imported, try again") from e


def _choose(parsed: Parsed, projects: list[str] | None) -> list[ProjectRecords]:
    if not projects:
        return list(parsed.projects.values())
    wanted = list(dict.fromkeys(slugs.slugify(p) for p in projects))
    unknown = [p for p in wanted if p not in parsed.projects]
    if unknown:
        raise NotFound(f"the file holds no project {', '.join(repr(p) for p in unknown)} "
                       f"(it holds {', '.join(parsed.projects) or 'none'})")
    return [parsed.projects[p] for p in wanted]


def _plans(tx: ReadTx, chosen: list[ProjectRecords], replace: bool) -> list[_Plan]:
    """A plan per project, or a refusal naming every project that already holds
    memories here (a restore of a whole store meets several at once)."""
    plans = [_plan(tx, p, replace) for p in chosen]
    purging = [pl.source.row["slug"] for pl in plans if pl.replace]
    if purging and not get_settings().allow_hard_delete:
        # --replace hard-deletes what the projects hold: the same switch gates it as
        # gates forget(hard)
        raise InvalidInput(f"--replace would hard-delete what {', '.join(map(repr, purging))} "
                           "hold, and hard delete is turned off here (ALLOW_HARD_DELETE); "
                           "nothing was imported")
    held = [pl.source.row["slug"] for pl in plans if pl.holds and not pl.replace]
    if held:
        names = ", ".join(repr(s) for s in held)
        others = [pl.source.row["slug"] for pl in plans if pl.source.row["slug"] not in held]
        raise InvalidInput(
            f"project{'s' if len(held) > 1 else ''} {names} already hold"
            f"{'' if len(held) > 1 else 's'} something here (or did: numbers were "
            "handed out); importing would mix two histories under the same item numbers. "
            "Import into another store, pass --replace to purge what they hold first"
            + (f", or import the others alone (--project {' --project '.join(others)})"
               if others else "") + "; nothing was imported")
    return plans


def _plan(tx: ReadTx, p: ProjectRecords, replace: bool) -> _Plan:
    slug = p.row["slug"]
    target = tx.project(slug)
    # A project that ever handed out an item number holds memories for this purpose,
    # even if every item was purged since: the file's #1 must not become what an agent
    # still holds as this project's #1 (filling is for a project never written to).
    holds = target is not None and (
        target["next_item_no"] > 1 or tx.holds_memories(target["id"])
        or any(each.records.holds(target) for each in extensions.installed()))
    if holds and not replace:  # refused (_plans names them all); nothing more to check
        return _Plan(source=p, target=target, holds=True, replace=False, kept_niches=[],
                     kept_types=[], held_items=0)
    have_niches = tx.niche_rows(target["id"]) if target else []
    have_types = tx.type_rows(target["id"]) if target else []
    replacing = target["id"] if holds else None
    # The target's project holds nothing once a replace has purged it, so it is dropped
    # and every row the file names is created with the file's id (an export of the
    # import is the file); the target's own niches and types the file lacks are kept,
    # with their ids. What is dropped frees its ids; nothing else may hold the file's.
    kept_niches = [n for n in have_niches if n["slug"] not in p.niches]
    kept_types = [t for t in have_types if t["slug"] not in p.types]
    kept_ids = {r["id"] for r in (*kept_niches, *kept_types)}
    dropped = {r["id"] for r in (*have_niches, *have_types) if r["id"] not in kept_ids}
    if target:
        dropped.add(target["id"])
    creates = [("project", slug, p.row["id"])] + [
        (kind, s, row["id"]) for kind, rows in (("niche", p.niches), ("type", p.types))
        for s, row in rows.items()]
    versions = [v["id"] for v in p.versions]
    in_use = tx.ids_in_use([i for _, _, i in creates] + versions)
    for kind, name, id_ in creates:
        if id_ in in_use and id_ not in dropped:
            raise InvalidInput(f"this store already has a {in_use[id_]} with the id of "
                               f"{slug!r}'s {kind} {name!r}: the file came from this store, "
                               "or was imported into it before; nothing was imported")
    held = tx.version_rows(replacing) if replacing else []
    own = {v["id"] for v in held}
    taken = [i for i in versions if i in in_use and i not in own]
    if taken:
        raise InvalidInput(f"this store already holds {len(taken)} of the versions of "
                           f"{slug!r} in the file (e.g. {taken[0]}) in another project: the "
                           "file came from this store, or was imported into it before; "
                           "nothing was imported")
    return _Plan(source=p, target=target, holds=holds, replace=replacing is not None,
                 kept_niches=kept_niches, kept_types=kept_types,
                 held_items=len({v["item_no"] for v in held}))


def _purge_project(tx: WriteTx, project_id: str, actor: str | None) -> int:
    """Every item the project holds, purged as a hard delete purges one (audited, with
    what was merged into it and its links), then any link left pointing at a number
    with no rows."""
    from .forgetting import purge_item

    numbers = sorted({v["item_no"] for v in tx.version_rows(project_id)})
    for n in numbers:
        if tx.item_version_ids(project_id, n):  # not already gone with an item it merged into
            purge_item(tx, project_id, n, actor, {"reason": "import_replace"})
    leftover = sorted({n for link in tx.link_rows(project_id)
                       for n in (link["from_item"], link["to_item"])})
    if leftover:
        tx.drop_links(project_id, leftover)
    return len(numbers)


def _restore(tx: WriteTx, plans: list[_Plan]) -> None:
    """Every project's definitions, then every version of all of them in one bulk load
    (a store indexes a large load best in one go), then the links between versions and
    between items."""
    versions: list[tuple[Row, bytes]] = []
    now = tx.now()
    for plan in plans:
        p = plan.source
        project_id = p.row["id"]
        project = dict(p.row)
        if plan.target is not None:
            # Numbers it handed out (and purged) are never reused. The row records when
            # this import filled it: its items carry the file's older times, so a listing
            # of it that began before would read them as untouched and could miss them;
            # its cursors are refused instead (items._listing_cursor).
            project["next_item_no"] = max(project["next_item_no"], plan.target["next_item_no"])
            project["updated_at"] = now
            tx.drop_empty_project(plan.target["id"])
        else:  # a file from a store whose clock ran ahead must not read as a later restore
            project["updated_at"] = min(project["updated_at"], now)
        tx.restore_project(project)
        restore_niches(tx, project_id, [*plan.kept_niches, *p.niches.values()])
        for row in (*plan.kept_types, *p.types.values()):
            tx.restore_type({**row, "project_id": project_id})
        for v in version_order(p):
            t = p.types[v["type"]]
            niche_id = p.niches[v["niche"]]["id"] if v["niche"] else None
            basis, _ = dedup.derive_dedup_basis(t["content_schema"], v["metadata"],
                                                v["content"])
            row = {**v, "project_id": project_id, "type_id": t["id"], "niche_id": niche_id}
            versions.append((row, dedup.compute_dedup_hash(project_id, t["id"], niche_id,
                                                           basis)))
    tx.restore_versions(versions)
    tx.set_successors([(v["id"], v["superseded_by_id"]) for plan in plans
                       for v in plan.source.versions if v["superseded_by_id"]])
    for plan in plans:
        p = plan.source
        tx.restore_links(p.row["id"], p.links)
        for each in extensions.installed():
            each.records.restore(tx, p.row, plan.target, p.added,
                                 {path: n["id"] for path, n in p.niches.items()})


def _report(parsed: Parsed, plans: list[_Plan], *, dry_run: bool, now: datetime,
            purged: dict[str, int]) -> ImportReport:
    out = []
    for plan in plans:
        p = plan.source
        action = ("created" if plan.target is None
                  else "replaced" if plan.replace else "filled")
        leads = [(max(v["recorded_at"], v["last_touched_at"] or v["recorded_at"]) - now)
                 .total_seconds() for v in p.versions]
        leads = [s for s in leads if s > 0]
        out.append(ProjectReport(
            slug=p.row["slug"], action=action, items=len({v["item_no"] for v in p.versions}),
            versions=len(p.versions), links=len(p.links), niches=len(p.niches),
            types=len(p.types), added={kind: len(rows) for kind, rows in p.added.items()},
            purged_items=purged.get(p.row["slug"], 0), kept=plan.kept,
            ahead=len(leads), ahead_seconds=max(leads, default=0.0)))
    return ImportReport(projects=out, dry_run=dry_run, release=parsed.header["release"],
                        left_out=parsed.left_out)
