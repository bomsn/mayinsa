"""Dynamic taxonomy: projects -> niches -> types. Created at runtime, nothing hardcoded.

TYPE is the load-bearing object: it carries the surfacing policy + merge mode +
priority + digest window + char limit + subject keys as DATA, so adding a new kind
of memory is an INSERT, never a code change.
"""

from __future__ import annotations

import difflib
from typing import Any

from .. import presets
from ..store import ReadTx, WriteTx, get_store
from . import hygiene, limits, refs
from . import kinds as kinds_
from .areas import ensure_niche_row
from .errors import Conflict, InvalidInput, NotFound, Rejected
from .slugs import check_new, slugify

_VALID_POLICIES = {"always", "digest", "on_query", "reference"}
_VALID_MERGE = {"canonical", "log"}


# --------------------------------------------------------------------------- #
# transaction-scoped helpers (used inside a larger transaction, e.g. remember)
# --------------------------------------------------------------------------- #


_GLOBAL_TITLE = "Global"
_GLOBAL_DESCRIPTION = (
    "Cross-project memory: preferences and patterns that apply to every project, "
    "plus a default open space for anything that does not belong to one project."
)
_GLOBAL_TYPES = (
    presets.TypeDef(
        "preference", "rule", "Preference",
        "Cross-project working preference that ALWAYS applies (how the operator likes "
        "things done, house rules). Surfaces in every project. One canonical row per "
        "aspect. Body: the user's reason, when they gave one.",
        subject_keys=("aspect",), priority=100, digest_n=5, char_limit=400,
    ),
    presets.TypeDef(
        "pattern", "note", "Pattern",
        "Reusable cross-project pattern or heuristic, surfaced when a hint matches. Durable "
        "and self-contained; not tied to one project.",
        priority=50, digest_n=5,
    ),
    presets.TypeDef(
        "note", "note", "Note",
        "Default open space: any durable global fact that does not fit another type yet. "
        "Surfaced on a matching hint.",
        priority=30, digest_n=5,
    ),
)


def ensure_project_row(
    tx: WriteTx, slug: str, title: str | None = None, description: str | None = None,
    preset: str | None = None,
) -> dict:
    """The project, created with ``preset`` (default: the default preset) if it doesn't
    exist. Every way a project comes into being goes through here, so a new project is
    never left without types to write to. A preset applies only at creation: naming one
    an existing project wasn't created with is refused rather than silently ignored,
    including when a concurrent writer created the project first."""
    slug = slugify(slug)
    chosen = preset_named(presets.DEFAULT if preset is None else preset)
    row = tx.project(slug)
    if row is None:
        check_new(slug, "project")
        if slug != refs.GLOBAL_SLUG:
            limits.room_for_a_project(tx)
        if slug == refs.GLOBAL_SLUG and preset is None:
            row = tx.insert_project(
                slug, title or _GLOBAL_TITLE, description or _GLOBAL_DESCRIPTION, {}
            )
            if row is not None:
                for t in _GLOBAL_TYPES:
                    ensure_type_def(tx, row["id"], t)
                return row
        else:
            row = tx.insert_project(slug, title, description, {presets.PROJECT_KEY: chosen.name})
            if row is not None:
                apply_preset(tx, row["id"], chosen)
                return row
        row = tx.project(slug)  # created concurrently: that writer's preset stands
        if row is None:
            raise Conflict(f"project {slug!r} was made and deleted at this very moment; try again")
    if preset is not None:
        current = preset_name(tx, row)
        if current != chosen.name:
            raise InvalidInput(f"project {row['slug']!r} already exists with the {current!r} "
                               "preset; a preset applies only when a project is created")
    return row


def preset_named(name: str) -> presets.Preset:
    try:
        return presets.REGISTRY[name]
    except KeyError:
        raise InvalidInput(f"unknown preset {name!r}; one of: "
                           f"{', '.join(presets.REGISTRY)}") from None


def apply_preset(tx: WriteTx, project_id: str, preset: presets.Preset) -> None:
    """Add the preset's types and niches the project lacks; existing ones stay as they are."""
    for t in preset.types:
        ensure_type_def(tx, project_id, t)
    for path in preset.niches:
        ensure_niche_row(tx, project_id, path)


def ensure_type_def(tx: WriteTx, project_id: str, t: presets.TypeDef) -> dict:
    return ensure_type_row(tx, project_id, t.slug, kind=t.kind, title=t.title,
                           description=t.description,
                           subject_keys=list(t.subject_keys), priority=t.priority,
                           digest_n=t.digest_n, char_limit=t.char_limit,
                           content_schema=t.content_schema, merge_mode=t.merge_mode)


def ensure_type_named(tx: WriteTx, project_row: dict, slug: str) -> dict:
    """A type a write names that may not exist yet (``create_missing``). A name a preset
    defines gets that definition (the project's own preset first, then the default, then
    any other), so an 'idea' saved into a project that lacks the type is a backlog item
    with a status and scores, and a 'content-ledger' entry keeps the ledger's dedup keys
    anywhere. One named after a kind is of that kind: what an app saves as a "rule" is in
    force like any other. Any other name becomes a note type."""
    row = tx.type(project_row["id"], slugify(slug))
    if row:
        return row
    own = presets.REGISTRY.get(preset_name(tx, project_row))
    others = [p for p in presets.REGISTRY.values() if p not in (own, presets.REGISTRY[presets.DEFAULT])]
    for preset in (own, presets.REGISTRY[presets.DEFAULT], *others):
        match = next((t for t in (preset.types if preset else ()) if t.slug == slugify(slug)), None)
        if match:
            return ensure_type_def(tx, project_row["id"], match)
    kind = kinds_.meant(slugify(slug))
    return ensure_type_row(tx, project_row["id"], slug, kind=kind if kind in kinds_.KINDS else None)


def type_to_write(tx: WriteTx, project_row: dict, slug: str, *, create: bool) -> dict:
    """The type a write names. One meant for every project is made on the spot, so
    that every project can use it."""
    if create or presets.everywhere(slugify(slug)):
        return ensure_type_named(tx, project_row, slug)
    return require_type_row(tx, project_row["id"], slug)


def _type_slugs(tx: ReadTx, project_id: str) -> set[str]:
    return {r["slug"] for r in tx.type_rows(project_id)}


def preset_name(tx: ReadTx, project_row: dict) -> str:
    """The preset this project was created with (see ``presets.name_of``)."""
    if presets.recorded(project_row) is not None:
        return presets.name_of(project_row, set())
    return presets.name_of(project_row, _type_slugs(tx, project_row["id"]))


def claim_preset(tx: ReadTx, project_id: str) -> presets.Preset | None:
    """The preset whose claim checks apply here: decided by the types the project holds."""
    return presets.with_claims(_type_slugs(tx, project_id))


def require_project_row(tx: ReadTx, slug: str) -> dict:
    row = tx.project(slugify(slug))
    if not row:
        hint = _did_you_mean(slugify(slug), [p["slug"] for p in tx.projects_with_counts()])
        raise NotFound(f"project {slug!r} does not exist{hint}")
    return row


def ensure_type_row(
    tx: WriteTx,
    project_id: str,
    slug: str,
    *,
    kind: str | None = None,
    surfacing_policy: str | None = None,
    merge_mode: str | None = None,
    subject_keys: list[str] | None = None,
    priority: int = 100,
    digest_n: int = 5,
    char_limit: int | None = None,
    description: str | None = None,
    content_schema: dict[str, Any] | None = None,
    title: str | None = None,
) -> dict:
    """Fetch a type, or create it (dynamic types).

    ``kind`` decides behaviour and implies the surfacing policy; without one, the policy
    implies the kind."""
    slug = slugify(slug)
    # Validate before looking up: an invalid request is refused whether or not the type
    # already exists (a preset may have created it first).
    kind, surfacing_policy, merge_mode = _resolve_kind(kind, surfacing_policy, merge_mode)
    if digest_n < 0:
        raise InvalidInput("digest_n must be >= 0")
    problem = hygiene.json_problem([content_schema, subject_keys])
    if problem:
        raise InvalidInput(f"content_schema or subject_keys {problem}")
    try:
        kinds_.check_field_schema(content_schema)
    except Rejected as e:
        raise InvalidInput(e.reason) from e
    row = tx.type(project_id, slug)
    if row:
        return row
    check_new(slug, "type")
    return tx.insert_type(
        project_id, slug, kind=kind, title=title, description=description,
        surfacing_policy=surfacing_policy, merge_mode=merge_mode,
        subject_keys=subject_keys or [], priority=priority, digest_n=digest_n,
        char_limit=char_limit, content_schema=content_schema,
    )


_POLICY_KIND = {"always": "rule", "digest": "record", "on_query": "note", "reference": "pointer"}


def _resolve_kind(kind: str | None, policy: str | None,
                  merge_mode: str | None) -> tuple[str, str, str]:
    if policy is not None and policy not in _VALID_POLICIES:
        raise InvalidInput(f"invalid surfacing_policy {policy!r}")
    if merge_mode is not None and merge_mode not in _VALID_MERGE:
        raise InvalidInput(f"invalid merge_mode {merge_mode!r}")
    if kind is None:
        policy = policy or "on_query"
        return _POLICY_KIND[policy], policy, merge_mode or "log"
    try:
        kind = kinds_.check_kind(kind)
    except Rejected as e:
        raise InvalidInput(e.reason) from e
    default_policy, default_mode = kinds_.KIND_DEFAULTS[kind]
    if policy is not None and policy != default_policy:
        raise InvalidInput(f"a {kinds_.said(kind)} type surfaces as {default_policy!r}, not {policy!r}")
    return kind, default_policy, merge_mode or default_mode


def _did_you_mean(name: str, names: list[str]) -> str:
    close = difflib.get_close_matches(name, names, n=3, cutoff=0.6)
    return f"; did you mean {', '.join(repr(c) for c in close)}?" if close else ""


def require_type_row(tx: ReadTx, project_id: str, slug: str) -> dict:
    row = tx.type(project_id, slugify(slug))
    if not row:
        rows = tx.type_rows(project_id)
        kind = kinds_.meant(slugify(slug))
        of_kind = sorted(r["slug"] for r in rows if r["kind"] == kind)
        hint = (f"; a {kinds_.said(kind)} is saved here as {' or '.join(map(repr, of_kind))}"
                if of_kind else _did_you_mean(slugify(slug), sorted(r["slug"] for r in rows)))
        raise NotFound(f"type {slug!r} does not exist in this project{hint}")
    return row


# --------------------------------------------------------------------------- #
# public API (own transaction) — used by interfaces
# --------------------------------------------------------------------------- #


def create_project(slug: str, title: str | None = None, description: str | None = None,
                   preset: str | None = None) -> dict:
    """Create a project from a preset (default: the default preset). Idempotent for an
    existing project, but a preset applies only at creation: asking an existing project
    for a different one is refused rather than silently ignored."""
    with get_store().write() as tx:
        return ensure_project_row(tx, slug, title, description, preset)


def find_project(slug: str) -> dict | None:
    """The project of that name, archived or not, or None."""
    with get_store().read() as tx:
        return tx.project(slugify(slug))


def list_projects() -> list[dict]:
    with get_store().read() as tx:
        return tx.projects_with_counts()


def list_niches(project_slug: str) -> list[dict]:
    with get_store().read() as tx:
        return tx.niches_with_counts(require_project_row(tx, project_slug)["id"])


def list_types(project_slug: str) -> list[dict]:
    with get_store().read() as tx:
        return tx.types_with_counts(require_project_row(tx, project_slug)["id"])


def create_type(
    project_slug: str,
    slug: str,
    *,
    kind: str | None = None,
    surfacing_policy: str | None = None,
    merge_mode: str | None = None,
    subject_keys: list[str] | None = None,
    priority: int = 100,
    digest_n: int = 5,
    char_limit: int | None = None,
    description: str | None = None,
    content_schema: dict[str, Any] | None = None,
) -> dict:
    with get_store().write() as tx:
        proj = ensure_project_row(tx, project_slug)
        return ensure_type_row(
            tx,
            proj["id"],
            slug,
            kind=kind,
            surfacing_policy=surfacing_policy,
            merge_mode=merge_mode,
            subject_keys=subject_keys,
            priority=priority,
            digest_n=digest_n,
            char_limit=char_limit,
            description=description,
            content_schema=content_schema,
        )


def create_niche(project_slug: str, slug: str) -> dict:
    with get_store().write() as tx:
        proj = ensure_project_row(tx, project_slug)
        return ensure_niche_row(tx, proj["id"], slug)
