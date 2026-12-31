"""What a key means where it is used.

A key names one thing for an area and everything below it. The same word in two areas beside
each other names two things: support's "tone" is not sales' "tone", and a write in one must
never take the place of the other's.
"""

from __future__ import annotations

from ..store import ReadTx, Row
from . import slugs


def line(path: str | None) -> list[str | None]:
    """The area itself, then each one above it, up to the project as a whole (None)."""
    return [*([path, *reversed(slugs.ancestor_paths(path))] if path else []), None]


def same_line(a: str | None, b: str | None) -> bool:
    """Whether one of the two areas lies within the other: somebody working in the narrower
    one gets what belongs to both."""
    return a in line(b) or b in line(a)


def wider(old: str | None, new: str | None) -> str | None:
    """Where a new version of an existing entry lives: the wider of the two when one contains
    the other, else where it already was (moving sideways needs an update)."""
    return new if new in line(old) else old


def meant(holders: list[Row], path: str | None) -> Row | None:
    """The live item a write at ``path`` corrects by its key: the one there, else the nearest
    above it, else the one below. With several below, none of them is what was meant, and
    the write stands for the project or area as a whole beside them."""
    at = {h["niche"]: h for h in holders}
    found = next((at[p] for p in line(path) if p in at), None)
    if found is not None:
        return found
    below = [h for h in holders if same_line(h["niche"], path)]
    return below[0] if len(below) == 1 else None


def taken(tx: ReadTx, type_id: str, subject: str | None, niche_id: str | None, *,
          but: tuple[str | None, ...] = ()) -> str | None:
    """The live version that holds this key in exactly this place (the store keeps one)."""
    if not subject:
        return None
    return next((h["id"] for h in tx.key_holders(type_id, subject)
                 if h["niche_id"] == niche_id and h["id"] not in but), None)
