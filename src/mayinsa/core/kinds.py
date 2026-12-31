"""What a type holds, and the lifecycle and typed fields its entries may carry. Pure.

A type's ``kind`` decides behaviour: rules pin, records digest, items are the backlog that
``list``/``rank`` serve, notes surface on a hint, pointers point.

What the store keeps as a code is said in the word everybody uses for it (``said``), and that
word is understood when it comes back (``meant``).
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from .errors import Rejected

KINDS = ("rule", "record", "item", "note", "pointer")

# kind -> (surfacing_policy, merge_mode) a new type of that kind gets by default.
KIND_DEFAULTS: dict[str, tuple[str, str]] = {
    "rule": ("always", "canonical"),
    "record": ("digest", "log"),
    "item": ("on_query", "log"),
    "note": ("on_query", "log"),
    "pointer": ("reference", "canonical"),
}

# Only rules and items have a lifecycle.
STATUSES: dict[str, tuple[str, ...]] = {
    "rule": ("proposed", "active", "retired"),
    "item": ("open", "active", "parked", "done", "dropped"),
}
# Item statuses that still need doing (what "what's open?" means).
OPEN_ITEM_STATUSES = ("open", "active", "parked")
# Finished: a listing leaves these out unless asked (and says how many it left out).
FINISHED_STATUSES = ("done", "dropped", "retired")
# An item still to do that nobody touched for this long is flagged stale, never closed:
# a backlog legitimately waits for months. Parked items wait on purpose, so they aren't.
STALE_AFTER_DAYS = 30
STALE_ITEM_STATUSES = ("open", "active")

_WORDS = {"pointer": "document", "proposed": "suggested"}
_CODES = {word: code for code, word in _WORDS.items()}


def said(code: str | None) -> str | None:
    """The word for a kind or a status."""
    return _WORDS.get(code, code) if code else code


def meant(word: str | None) -> str | None:
    """The kind or the status somebody names."""
    return _CODES.get(word, word) if word else word


def every(codes: Iterable[str]) -> str:
    return ", ".join(said(c) or c for c in codes)


# Who directed a write. Callers may claim only these; 'import' and 'system' are set by
# the server, and 'user_verified' by the prompt-verification hook.
CALLER_ORIGINS = ("user", "agent")

# Built-in typed fields: ROI scoring, each an integer 1..5.
_SCORE = (1, 5)
ROI_FIELDS = ("impact", "effort", "confidence")
BUILTIN_FIELDS: dict[str, tuple[int, int]] = {name: _SCORE for name in ROI_FIELDS}
# A typed field ranks as a float on every store (and in a cursor), and whole numbers are
# exact in one only up to 2^53: past it SQLite compares exactly, Postgres and Python
# round, and a listing's order would differ from its cursor's.
FIELD_LIMIT = 2**53


def check_kind(kind: str) -> str:
    code = meant(kind)
    if code not in KINDS:
        raise Rejected(f"unknown kind {kind!r}; one of: {every(KINDS)}")
    return code


def default_status(kind: str, origin: str) -> str | None:
    """A rule the agent inferred waits as 'proposed' (self-generated guidance hurts);
    one the user directed is in force at once. Items start open."""
    if kind == "rule":
        return "proposed" if origin == "agent" else "active"
    if kind == "item":
        return "open"
    return None


def check_status(kind: str, type_slug: str, status: str | None) -> str | None:
    if status is None:
        return None
    allowed = STATUSES.get(kind)
    if not allowed:
        raise Rejected(f"{type_slug!r} holds {said(kind)}s, which have no status")
    code = meant(status)
    if code not in allowed:
        raise Rejected(f"status {status!r} is not valid for a {kind}; one of: {every(allowed)}")
    return code


def check_origin(origin: str | None) -> str:
    if origin is None:
        return "user"
    if origin not in CALLER_ORIGINS:
        raise Rejected(f"origin {origin!r} is not valid; one of: {', '.join(CALLER_ORIGINS)}")
    return origin


def _field_specs(content_schema: dict | None, *, declaring: bool = False) -> dict[str, tuple[int, int]]:
    """Built-in fields plus integer ranges a type declares in content_schema['typed_fields']:
    ``{"typed_fields": {"reach": {"min": 0, "max": 100}}}``. (content_schema['fields'] is
    a different key: the metadata field names a structured log type renders.)
    A range past ``FIELD_LIMIT`` is refused when declared; one that is stored all the same is
    narrowed to it, so no value past the limit is written."""
    specs = dict(BUILTIN_FIELDS)
    declared = (content_schema or {}).get("typed_fields") or {}
    if not isinstance(declared, dict):
        raise Rejected("content_schema.typed_fields must map field names to {min, max}")
    for name, spec in declared.items():
        if name in BUILTIN_FIELDS:
            # ROI divides by effort: a redeclared 0..n range would let a score break it.
            raise Rejected(f"field {name!r} is a built-in score (1-5) and can't be redeclared")
        lo = spec.get("min") if isinstance(spec, dict) else None
        hi = spec.get("max") if isinstance(spec, dict) else None
        if (not isinstance(lo, int) or not isinstance(hi, int) or isinstance(lo, bool)
                or isinstance(hi, bool) or lo > hi):
            raise Rejected(f"field {name!r} needs whole-number min <= max in content_schema.typed_fields")
        if declaring and max(abs(lo), abs(hi)) > FIELD_LIMIT:
            raise Rejected(f"field {name!r}: min and max must lie within -{FIELD_LIMIT:,} and "
                           f"{FIELD_LIMIT:,} (2^53, where whole numbers stay exact everywhere)")
        specs[name] = (max(lo, -FIELD_LIMIT), min(hi, FIELD_LIMIT))
    return specs


def is_ledger(content_schema: dict | None) -> bool:
    """A type whose entries are told apart by their fields: its lines are read by those, not as
    prose."""
    return bool((content_schema or {}).get("dedup_keys"))


def field_names(content_schema: dict | None) -> set[str]:
    """The typed fields a type accepts: the built-in scores plus its declared ones."""
    return set(_field_specs(content_schema))


def check_field_schema(content_schema: dict | None, *, declaring: bool = True) -> None:
    """Refuse a malformed field declaration when the type is created, not on every write.
    ``declaring=False`` checks one a store already holds (an import), where a range past
    ``FIELD_LIMIT`` is kept and read narrowed."""
    _field_specs(content_schema, declaring=declaring)


def check_fields(fields: dict[str, Any] | None, content_schema: dict | None) -> dict[str, Any]:
    """Validate a change set of typed fields; a ``None`` value clears that field."""
    if not fields:
        return {}
    specs = _field_specs(content_schema)
    out: dict[str, Any] = {}
    for name, value in fields.items():
        if name not in specs:
            raise Rejected(f"unknown field {name!r}; allowed: {', '.join(sorted(specs))}")
        if value is None:
            out[name] = None
            continue
        lo, hi = specs[name]
        if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
            raise Rejected(f"{name} must be a whole number {lo}-{hi}, got {value!r}")
        out[name] = value
    return out


def merge_fields(old: dict[str, Any], new: dict[str, Any], *,
                 now: datetime | None = None) -> dict[str, Any]:
    """Apply a validated change set (``None`` removes a field). ``scored_at`` moves only
    when a score actually changes, so replaying the same scores is not a new version and
    a stale score can be told from a fresh one."""
    merged = {k: v for k, v in {**old, **new}.items() if v is not None}
    if any(merged.get(f) != old.get(f) for f in ROI_FIELDS):
        if any(f in merged for f in ROI_FIELDS):
            merged["scored_at"] = (now or datetime.now(UTC)).isoformat(timespec="seconds")
        else:
            merged.pop("scored_at", None)
    return merged


def roi(fields: dict[str, Any]) -> float | None:
    """impact x confidence / effort, or None until all three are scored."""
    # a bool is an int to Python, never a score (both stores rank by the same rule)
    if (any(not isinstance(fields.get(f), int) or isinstance(fields.get(f), bool)
            for f in ROI_FIELDS) or fields["effort"] <= 0):
        return None
    return fields["impact"] * fields["confidence"] / fields["effort"]
