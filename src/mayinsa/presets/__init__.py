"""Presets: the starting taxonomy a new project gets, and the reads a domain adds.

A preset is data: the types a project starts with (their kind and description route
every write), the niches to pre-create, and the domain behaviour the core must not
hardcode: which types hold published claims (``find_claims`` checks those for drift),
the hint a pack shows when they exist, and the hints that count a type's entries (how
many dead ends are recorded, and how to check them before trying an approach).

A project records the preset it was created with in ``fg_projects.metadata['preset']``
(one created before presets has none: it counts as the preset whose claim types it
holds, else the default). The claim checks, though, follow the types a project HOLDS,
not how it was created: a project that has a preset's claim types gets that preset's
checks, whichever build or path created it (``log_entry`` adds the GTM ledger to any
project). That is exactly what the old hardcoded check did, so existing projects behave
as before with no data change. Applying a preset only adds what is missing; it never
changes a type or niche that exists.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

PROJECT_KEY = "preset"
DEFAULT = "default"


@dataclass(frozen=True)
class TypeDef:
    slug: str
    kind: str
    title: str
    description: str
    subject_keys: tuple[str, ...] = ()
    priority: int = 100
    digest_n: int = 5
    char_limit: int | None = None
    content_schema: dict[str, Any] | None = field(default=None, hash=False)
    merge_mode: str | None = None  # the kind's default unless set (a keyed note: canonical)


@dataclass(frozen=True)
class Preset:
    name: str
    description: str
    types: tuple[TypeDef, ...]
    niches: tuple[str, ...] = ()
    # Types holding what the project has published; find_claims searches only these.
    claim_types: tuple[str, ...] = ()
    # Shown in a pack while any claim type exists.
    drift_hint: str | None = None
    # (type slug, hint with {n}): shown in a pack while the project holds n > 0 live
    # entries of that type, whichever preset created the project or the type.
    count_hints: tuple[tuple[str, str], ...] = ()
    # Types whose recent live entries appear read-only in the weekly proposals digest
    # (never hardcoded in core/).
    decision_types: tuple[str, ...] = ()
    dead_end_types: tuple[str, ...] = ()

    def type(self, slug: str) -> TypeDef:
        return next(t for t in self.types if t.slug == slug)


def _registry() -> dict[str, Preset]:
    from . import default, gtm

    return {p.name: p for p in (default.PRESET, gtm.PRESET)}


REGISTRY: dict[str, Preset] = _registry()


def recorded(project_row: dict) -> str | None:
    return (project_row.get("metadata") or {}).get(PROJECT_KEY)


def with_claims(type_slugs: set[str]) -> Preset | None:
    """The preset whose claim checks apply to a project holding these types, if any."""
    for preset in REGISTRY.values():
        if preset.claim_types and type_slugs & set(preset.claim_types):
            return preset
    return None


def count_hints(type_counts: dict[str, int]) -> list[str]:
    """The count hints for the types a project holds with live entries, once per type,
    in registry order. Decided by the data the project holds, like the claim checks."""
    hints: dict[str, str] = {}
    for preset in REGISTRY.values():
        for slug, hint in preset.count_hints:
            if type_counts.get(slug) and slug not in hints:
                hints[slug] = hint.format(n=type_counts[slug])
    return list(hints.values())


def name_of(project_row: dict, type_slugs: set[str]) -> str:
    """The preset a project was created with: the recorded name (even one this build
    does not know), else (a project from before presets) the one whose claim types it
    holds, else the default."""
    name = recorded(project_row)
    if name is not None:
        return name
    return (with_claims(type_slugs) or REGISTRY[DEFAULT]).name


def decision_types() -> frozenset[str]:
    """Type slugs across presets that hold decisions (read-only weekly digest)."""
    return frozenset(slug for preset in REGISTRY.values() for slug in preset.decision_types)


def dead_end_types() -> frozenset[str]:
    """Type slugs across presets that hold dead ends (read-only weekly digest)."""
    return frozenset(slug for preset in REGISTRY.values() for slug in preset.dead_end_types)
