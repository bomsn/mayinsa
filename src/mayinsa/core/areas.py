"""Finding the area a path names, and making it where a write may.

An area keeps the paths it had before. Apps are set up with a path (a key's or a client's own
area, a habit in an agent's instructions), so an old one still leads to the area it named. A
path an area has now always wins over one that another area had.
"""

from __future__ import annotations

import difflib

from .. import identity
from ..store import ReadTx, WriteTx
from . import hygiene, refs
from .errors import NotFound
from .slugs import PROJECT_WIDE, ancestor_paths, check_new, slugify, slugify_path


def path_now(tx: ReadTx, project_id: str, path: str) -> str:
    """Where ``path`` leads today: itself, unless it (or the nearest known area above it) is a
    path that an area had before."""
    path = slugify_path(path)
    if tx.niche(project_id, path):
        return path
    moved = {old: r["slug"] for r in tx.renamed_niches(project_id) for old in r["old_paths"]}
    while moved:
        known = next((p for p in (path, *reversed(ancestor_paths(path)))
                      if p in moved or tx.niche(project_id, p)), None)
        if known is None or tx.niche(project_id, known):
            break
        path = moved[known] + path[len(known):]
    return path


def caller_default_niche(project_slug: str) -> str | None:
    """The caller's pinned default area for ``project_slug``, or None.

    The global project never uses areas. When a hosted key pins BOTH a
    ``default_project`` and a ``default_niche``, the area applies only on that
    project so cross-project calls never leak or auto-create that area elsewhere.
    """
    if project_slug == refs.GLOBAL_SLUG:
        return None
    caller = identity.current()
    if caller is None:
        return None
    default_proj = hygiene.given(caller.default_project)
    if default_proj is not None and slugify(default_proj) != project_slug:
        return None
    raw = hygiene.given(caller.default_niche)
    return slugify_path(raw) if raw is not None else None


def callers_own(tx: ReadTx, project: dict) -> str | None:
    """The same, at the path it has today."""
    path = caller_default_niche(project["slug"])
    return path_now(tx, project["id"], path) if path else None


def to_write_in(tx: WriteTx, project: dict, niche: str | None, *,
                create: bool) -> tuple[dict | None, str | None]:
    """The area a write names (None: the whole project), or the caller's own. One of theirs
    that doesn't exist yet comes back as a path instead: it is made once something really goes
    into it, so a refused write, or a correction that stays where it was, leaves none behind."""
    if not niche:
        default = callers_own(tx, project)
        row = tx.niche(project["id"], default) if default else None
        return row, None if row else default
    if niche.strip() == PROJECT_WIDE:
        return None, None
    find = ensure_niche_row if create else require_niche_row
    return find(tx, project["id"], niche), None


def ensure_niche_row(tx: WriteTx, project_id: str, path: str) -> dict:
    """Ensure a niche PATH exists, creating every ancestor along the way (so writing
    to 'gtm/reddit' also materializes 'gtm'). Returns the leaf niche row."""
    path = slugify_path(path)
    found = tx.niche(project_id, path)
    if found:
        return found
    tx.hold_niches(project_id)  # a rename under way would leave the new area beside its parent
    return make(tx, project_id, path_now(tx, project_id, path))


def make(tx: WriteTx, project_id: str, path: str) -> dict:
    """The area at exactly this path, with those above it, whatever had the name before."""
    row: dict | None = None
    for one in (*ancestor_paths(path), path):
        above, row = row, tx.niche(project_id, one)
        if row is None:
            check_new(one, "area")
            row = tx.ensure_niche(project_id, one, above["id"] if above else None)
    return row


def require_niche_row(tx: ReadTx, project_id: str, path: str) -> dict:
    """The niche at ``path``, or NotFound naming the closest existing paths.

    A mistyped niche must fail loudly: silently minting 'gtm/redit' would file the
    memory where no future context() call looks, which is worse than an error.
    """
    path = path_now(tx, project_id, path)
    row = tx.niche(project_id, path)
    if row:
        return row
    close = difflib.get_close_matches(path, tx.niche_slugs(project_id), n=3, cutoff=0.6)
    hint = f"; did you mean {', '.join(repr(c) for c in close)}?" if close else ""
    raise NotFound(
        f"area {path!r} does not exist{hint} "
        "(pass create_missing=true to create it deliberately)"
    )


def resolve_scope_niche_ids(tx: ReadTx, project_id: str, path: str) -> list[str]:
    """The niche ids in scope for a query at ``path``: the path itself plus every
    ancestor that exists (inheritance downward). Project-wide (niche_id IS NULL) is
    always additionally included by the caller."""
    path = path_now(tx, project_id, path)
    return tx.niche_ids(project_id, [*ancestor_paths(path), path])


def niche_children(tx: ReadTx, project_id: str, parent: str | None) -> list[dict]:
    """Direct child niches of ``parent`` (or the top-level niches when parent is None),
    with live-memory counts: used to advertise drill-down options in the catalog."""
    return tx.niche_children(project_id, slugify_path(parent) if parent else None, 25)
