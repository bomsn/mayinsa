"""Dynamic taxonomy: projects -> niches -> types. Created at runtime, nothing hardcoded.

TYPE is the load-bearing object: it carries the surfacing policy + merge mode +
priority + digest window + char limit + subject keys as DATA, so adding a new kind
of memory is an INSERT, never a code change.
"""

from __future__ import annotations

import difflib
import re
from typing import Any

from .. import identity, presets
from ..config import get_settings
from ..store import ReadTx, WriteTx, get_store
from . import hygiene, refs
from . import kinds as kinds_
from .errors import InvalidInput, NotFound, Rejected

_SLUG_STRIP = re.compile(r"[^a-z0-9]+")

_VALID_POLICIES = {"always", "digest", "on_query", "reference"}
_VALID_MERGE = {"canonical", "log"}


def slugify(text: str) -> str:
    slug = _SLUG_STRIP.sub("-", text.strip().lower()).strip("-")
    if not slug:
        raise InvalidInput(f"cannot derive a slug from {text!r}")
    return slug


def slugify_agent(text: str) -> str:
    """Canonical handle for a named agent (lowercase ``[a-z0-9][a-z0-9-]*``, at most
    ``MAX_NAME_CHARS`` characters). Safe in SQL, TOML, JSON, shells, YAML front matter
    and provenance tags."""
    slug = _SLUG_STRIP.sub("-", text.strip().lower()).strip("-")
    if not slug:
        raise InvalidInput(
            f"{text!r} is not a valid agent handle (use lowercase letters, digits and "
            f"hyphens, at most {MAX_NAME_CHARS} chars)"
        )
    if len(slug) > MAX_NAME_CHARS:
        raise InvalidInput(
            f"an agent handle may have at most {MAX_NAME_CHARS} characters; "
            f"{slug[:20]}... has {len(slug)}"
        )
    return slug


# The niche an edit names to move an item out of every niche, to the whole project: the
# root of the niche paths. No niche can be called this (it slugifies to nothing).
PROJECT_WIDE = "/"


def slugify_path(path: str) -> str:
    """A niche is a '/'-separated path (e.g. 'gtm/reddit'), so one project can nest
    areas -> activities to any depth. Each segment is slugified independently."""
    segs = [slugify(s) for s in path.split("/") if s.strip()]
    if not segs:
        raise InvalidInput(f"cannot derive a niche path from {path!r}")
    return "/".join(segs)


def validate_niche_path(path: str) -> str:
    """Canonical niche path validated against per-segment length limits (``MAX_NAME_CHARS``),
    used when pinning a default department at install or startup."""
    if path.strip() == PROJECT_WIDE:
        raise InvalidInput(
            f"{PROJECT_WIDE!r} is project-wide; omit --niche to leave the default project-wide"
        )
    slug = slugify_path(path)
    _new_name(slug, "niche")
    return slug


def ancestor_paths(path: str) -> list[str]:
    """['gtm'] for 'gtm/reddit'; [] for 'gtm'. Excludes the path itself."""
    segs = slugify_path(path).split("/")
    return ["/".join(segs[:i]) for i in range(1, len(segs))]


def caller_default_niche(project_slug: str) -> str | None:
    """The caller's pinned default department for ``project_slug``, or None.

    The global project never uses departments. When a hosted key pins BOTH a
    ``default_project`` and a ``default_niche``, the department applies only on that
    project so cross-project calls never leak or auto-create that department elsewhere.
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


# --------------------------------------------------------------------------- #
# transaction-scoped helpers (used inside a larger transaction, e.g. remember)
# --------------------------------------------------------------------------- #


def get_project_row(tx: ReadTx, slug: str) -> dict | None:
    return tx.project(slug)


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
        _new_name(slug, "project")
        caller = identity.current()
        if caller and caller.user_id and slug != refs.GLOBAL_SLUG:
            limit = get_settings().quota_max_projects
            if limit > 0:
                tx.lock_tenant_quota(caller.user_id)
                if tx.count_projects(exclude_slug=refs.GLOBAL_SLUG) >= limit:
                    raise InvalidInput(
                        f"workspace project limit reached ({limit} projects); "
                        "archive or remove unused projects before creating another"
                    )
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
            raise InvalidInput(
                f"project {slug!r} could not be created (run post-deploy migrations before "
                "reusing slugs across accounts)"
            )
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
    anywhere; any other name becomes a note type."""
    row = tx.type(project_row["id"], slugify(slug))
    if row:
        return row
    own = presets.REGISTRY.get(preset_name(tx, project_row))
    others = [p for p in presets.REGISTRY.values() if p not in (own, presets.REGISTRY[presets.DEFAULT])]
    for preset in (own, presets.REGISTRY[presets.DEFAULT], *others):
        match = next((t for t in (preset.types if preset else ()) if t.slug == slugify(slug)), None)
        if match:
            return ensure_type_def(tx, project_row["id"], match)
    return ensure_type_row(tx, project_row["id"], slug)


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


# A name becomes a path segment (the Markdown export writes <project>/<kind>/<type>/<n>.md,
# and Windows refuses a path past 260 characters by default) and is shown on every line
# that names it. Checked when a name is created; one that exists keeps working.
MAX_NAME_CHARS = 64


def _new_name(slug: str, what: str) -> None:
    long = next((s for s in slug.split("/") if len(s) > MAX_NAME_CHARS), None)
    if long is not None:
        raise InvalidInput(f"a {what} name may have at most {MAX_NAME_CHARS} characters "
                           f"(per '/' part); {long[:20]}... has {len(long)}")


def _ensure_single_niche(tx: WriteTx, project_id: str, slug: str) -> dict:
    found = tx.niche(project_id, slug)
    if found:
        return found
    _new_name(slug, "niche")
    return tx.ensure_niche(project_id, slug)


def ensure_niche_row(tx: WriteTx, project_id: str, path: str) -> dict:
    """Ensure a niche PATH exists, creating every ancestor along the way (so writing
    to 'gtm/reddit' also materializes 'gtm'). Returns the leaf niche row."""
    path = slugify_path(path)
    for anc in ancestor_paths(path):
        _ensure_single_niche(tx, project_id, anc)
    return _ensure_single_niche(tx, project_id, path)


def require_niche_row(tx: ReadTx, project_id: str, path: str) -> dict:
    """The niche at ``path``, or NotFound naming the closest existing paths.

    A mistyped niche must fail loudly: silently minting 'gtm/redit' would file the
    memory where no future context() call looks, which is worse than an error.
    """
    path = slugify_path(path)
    row = tx.niche(project_id, path)
    if row:
        return row
    close = difflib.get_close_matches(path, tx.niche_slugs(project_id), n=3, cutoff=0.6)
    hint = f"; did you mean {', '.join(repr(c) for c in close)}?" if close else ""
    raise NotFound(
        f"niche {path!r} does not exist{hint} "
        "(pass create_missing=true to create it deliberately)"
    )


def resolve_scope_niche_ids(tx: ReadTx, project_id: str, path: str) -> list[str]:
    """The niche ids in scope for a query at ``path``: the path itself plus every
    ancestor that exists (inheritance downward). Project-wide (niche_id IS NULL) is
    always additionally included by the caller."""
    return tx.niche_ids(project_id, ancestor_paths(path) + [slugify_path(path)])


def niche_children(tx: ReadTx, project_id: str, parent: str | None) -> list[dict]:
    """Direct child niches of ``parent`` (or the top-level niches when parent is None),
    with live-memory counts — used to advertise drill-down options in the catalog."""
    return tx.niche_children(project_id, slugify_path(parent) if parent else None, 25)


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

    ``kind`` decides behaviour and implies the surfacing policy a pre-v2 build reads;
    without one, the policy implies the kind (the legacy call shape)."""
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
    _new_name(slug, "type")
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
        kinds_.check_kind(kind)
    except Rejected as e:
        raise InvalidInput(e.reason) from e
    default_policy, default_mode = kinds_.KIND_DEFAULTS[kind]
    if policy is not None and policy != default_policy:
        raise InvalidInput(f"a {kind} type surfaces as {default_policy!r}, not {policy!r}")
    return kind, default_policy, merge_mode or default_mode


def _did_you_mean(name: str, names: list[str]) -> str:
    close = difflib.get_close_matches(name, names, n=3, cutoff=0.6)
    return f"; did you mean {', '.join(repr(c) for c in close)}?" if close else ""


def require_type_row(tx: ReadTx, project_id: str, slug: str) -> dict:
    row = tx.type(project_id, slugify(slug))
    if not row:
        hint = _did_you_mean(slugify(slug), sorted(_type_slugs(tx, project_id)))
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


def provision_workspace(user_id: str) -> dict | None:
    """Idempotently ensure the tenant's isolated ``global`` project exists."""
    with identity.acting_as(identity.Caller(actor=f"user:{user_id}", user_id=user_id)):
        try:
            with get_store().write() as tx:
                return ensure_project_row(tx, refs.GLOBAL_SLUG)
        except InvalidInput:
            # During the brief Stage 1 -> Stage 2 deploy window fg_projects_slug_key still
            # exists; workspace provisioning proceeds once Stage 2 finishes.
            return None
