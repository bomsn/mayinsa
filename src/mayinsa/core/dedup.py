"""Deterministic dedup + canonical-key derivation (no LLM).

Layered like the best OSS cores, minus their LLM judge:
  1. exact content hash within scope  -> instant duplicate detection
  2. trigram near-duplicate similarity -> catch reworded restatements (trigram.py,
     applied by merge.py)
  3. canonical subject key             -> keyed supersession, not fuzzy guessing
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

_WS = re.compile(r"\s+")
_PUNCT = re.compile(r"[^\w\s]")


def normalize_for_hash(text: str) -> str:
    """Aggressive normalization for equality: lowercase, strip punctuation, collapse ws."""
    t = _PUNCT.sub(" ", text.lower())
    return _WS.sub(" ", t).strip()


def compute_dedup_hash(project_id: str, type_id: str, niche_id: str | None, basis: str) -> bytes:
    """Exact-duplicate key, scoped to (project, type, niche). Only blocks live rows.

    ``basis`` is normally the content, but for structured log types it is the
    composed dedup-key value (see ``derive_dedup_basis``) so that e.g. two ledger
    entries with the same claim on DIFFERENT dates hash differently and both persist.
    """
    payload = "\x1f".join(
        [str(project_id), str(type_id), str(niche_id or ""), normalize_for_hash(basis)]
    )
    return hashlib.sha256(payload.encode("utf-8")).digest()


def _key_part(metadata: dict[str, Any], key: str) -> str:
    # A missing key and an explicit null are the same: no value (never the text "none").
    value = metadata.get(key)
    return "" if value is None else str(value).strip().lower()


def key_scope(content_schema: dict[str, Any] | None, metadata: dict[str, Any]) -> dict[str, str]:
    """The dedup-key parts a write supplies when it supplies only some of them. Such a
    write is matched only against entries that share those parts (see
    ``derive_dedup_basis``); a full key or no key has no scope."""
    keys = (content_schema or {}).get("dedup_keys") or []
    parts = {k: _key_part(metadata, k) for k in keys}
    present = {k: v for k, v in parts.items() if v}
    return present if present and len(present) < len(parts) else {}


def derive_dedup_basis(
    content_schema: dict[str, Any] | None, metadata: dict[str, Any], content: str
) -> tuple[str, bool]:
    """Return (basis, is_keyed). When a log type declares ``dedup_keys`` and the
    metadata supplies every one of them, identity is the composed key (exact match)
    rather than the prose — so legitimately different entries are never swallowed by
    trigram similarity, and true re-submits of the same key dedup cleanly.

    A partial key identifies nothing on its own (two claimless posts on one day share
    'date|platform|'), and the text alone would match posts from other dates. So the
    write's identity is its text WITHIN the parts it gives: the exact-match basis joins
    them with the text, and near-duplicates are looked for only among entries sharing
    them (``key_scope``)."""
    keys = (content_schema or {}).get("dedup_keys") if content_schema else None
    if keys:
        parts = [_key_part(metadata, k) for k in keys]
        if all(parts):
            return ("|".join(parts), True)
        if any(parts):
            return ("|".join(parts) + "\x1f" + content, False)
    return (content, False)


THE_ONE = "the one"


def one_each(content_schema: dict[str, Any] | None) -> bool:
    """Whether a type holds one entry for the project and one for each area, replaced each time."""
    return bool((content_schema or {}).get("one_each"))


def derive_subject(
    subject_keys: list[str],
    metadata: dict[str, Any],
    merge_mode: str,
    explicit_subject: str | None,
    content_schema: dict[str, Any] | None = None,
) -> str | None:
    """The canonical key value for a memory, or None when it has none.

    A canonical write replaces the live row holding the same key, so the key must come
    from the caller: an explicit subject, else every one of the type's subject_keys
    present in metadata. Without one the write is its own entry: a key made up here
    would let it silently replace an unrelated memory. A type that
    itself says it holds one entry for each place (``one_each``) is the exception.
    """
    if merge_mode != "canonical":
        return None
    if one_each(content_schema):
        return THE_ONE
    if explicit_subject and explicit_subject.strip():
        return explicit_subject.strip().lower()
    if subject_keys:
        parts = [_key_part(metadata, k) for k in subject_keys]
        if all(parts):
            return "|".join(parts)
    return None
