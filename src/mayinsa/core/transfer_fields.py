"""How each value of an export file is checked before anything is written."""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any

from . import hygiene, refs, slugs
from .errors import InvalidInput
from .transfer_out import TIME_FORMAT

_MAX_DEPTH = 32  # nesting a stored JSON value may have (reads bound it the same way)
_MAX_INT = 2**63 - 1


class Bad(Exception):
    """A value that doesn't fit its field (the caller adds the line and field)."""


def text_value(value: Any) -> str:
    if not isinstance(value, str):
        raise Bad("must be text")
    if "\x00" in value:
        raise Bad("holds a NUL character, which no store keeps")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise Bad("is not valid Unicode text (a lone surrogate)") from None
    return value


def nonempty(value: Any) -> str:
    if not text_value(value).strip():
        raise Bad("must not be empty")
    return value


def slug_value(value: Any) -> str:
    try:
        ok = slugs.slugify(text_value(value)) == value
    except InvalidInput:
        ok = False
    if not ok:
        raise Bad(f"{value!r} is not a slug (lowercase letters, digits and hyphens)")
    return value


def path_value(value: Any) -> str:
    try:
        ok = slugs.slugify_path(text_value(value)) == value
    except InvalidInput:
        ok = False
    if not ok:
        raise Bad(f"{value!r} is not the path of an area (slugs joined by '/')")
    return value


def agent_value(value: Any) -> str:
    try:
        ok = slugs.slugify_agent(text_value(value)) == value
    except InvalidInput:
        ok = False
    if not ok:
        raise Bad(f"{value!r} is not an agent handle (lowercase letters, digits and hyphens, "
                   f"at most {slugs.MAX_NAME_CHARS} chars)")
    return value


_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z")


def uuid_value(value: Any) -> str:
    if not isinstance(value, str) or not _UUID.fullmatch(value):
        raise Bad("must be a lowercase UUID")
    return value


def time_value(value: Any) -> datetime:
    if not isinstance(value, str) or not _TIME.fullmatch(value):
        raise Bad("must be a UTC time like 2026-10-17T12:00:00.000000Z")
    try:
        return datetime.strptime(value, TIME_FORMAT).replace(tzinfo=UTC)
    except ValueError:
        raise Bad(f"{value!r} is not a real time") from None


def day_value(value: Any) -> str:
    try:
        if date.fromisoformat(text_value(value)).isoformat() == value:
            return value
    except ValueError:
        pass
    raise Bad("must be a day like 2026-12-30")


def whole(low: int, high: int = _MAX_INT) -> Callable[[Any], int]:
    def check(value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise Bad(f"must be a whole number from {low:,} to {high:,}")
        return value
    return check


# Item numbers no store can hand out are refused: a counter past them could never draw
# again, and a cursor or a reference could never name them (refs.MAX_ITEM_NO).
ITEM_NO = whole(1, refs.MAX_ITEM_NO)


def salience_value(value: Any) -> float:
    # what both stores hold exactly: Postgres keeps salience in a 4-byte real (it refuses
    # 1e39 and 1e-50), and the write path only ever adds 0.1 to 1.0
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or not 0 <= value <= 1e6
            or 0 < value < 1e-6):
        raise Bad("must be a number from 0 to 1,000,000 (0, or at least 0.000001)")
    return float(value)


def one_of(*allowed: str) -> Callable[[Any], str]:
    def check(value: Any) -> str:
        if value not in allowed:
            raise Bad(f"must be one of {', '.join(allowed)}")
        return value
    return check


def json_value(value: Any, depth: int = 0) -> Any:
    if depth > _MAX_DEPTH:
        raise Bad(f"is nested deeper than {_MAX_DEPTH} levels")
    if isinstance(value, float) and not math.isfinite(value):
        # json.loads reads NaN, Infinity and 1e400 (inf); no store keeps them as JSON
        raise Bad("holds a number JSON can't hold (NaN or infinite)")
    if isinstance(value, str):
        return text_value(value)
    if isinstance(value, dict):
        for key, item in value.items():
            text_value(key)
            json_value(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            json_value(item, depth + 1)
    return value


def json_object(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise Bad("must be a JSON object")
    # as a store keeps it (1e16 an integer, no -0.0): a dedup hash recomputed from it is
    # the one a write of the same value computes
    return hygiene.as_stored(json_value(value))


def texts(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise Bad("must be a list of text")
    return [text_value(v) for v in value]


def paths(value: Any) -> list[str]:
    return [path_value(v) for v in texts(value)]


def optional(check: Callable[[Any], Any]) -> Callable[[Any], Any]:
    def maybe(value: Any) -> Any:
        return None if value is None else check(value)
    return maybe
