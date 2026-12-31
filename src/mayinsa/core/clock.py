"""Dates people choose, on their own clock.

What is kept is the day (and time) as chosen, with the name of the clock it was chosen on, so
"at 9" stays at 9 when the clocks change and "December 30" stays that day. The moment it
falls due is worked out from them, in one place: ``Clock.due``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..config import get_settings
from ..store import ReadTx
from .errors import InvalidInput

_RELATIVE = re.compile(r"\+(\d{1,4})d")
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
_HOW = 'write "2026-12-30", "2026-12-30 17:00", "today", "tomorrow" or "+3d"'


def zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise InvalidInput(f'{name!r} is not a time zone; write one like "Europe/Paris"') from None


@dataclass(frozen=True)
class Due:
    """A day, and a time when one was given."""

    on: date
    at: time | None = None

    def __str__(self) -> str:
        return f"{self.on}" + (f" {self.at:%H:%M}" if self.at else "")


@dataclass(frozen=True)
class Clock:
    """The clock dates are meant on. No name: this machine's own, whose rules the system
    knows on every platform."""

    name: str | None = None

    def moment(self, day: date, at: time) -> datetime:
        """That wall time as a moment. A time the clocks skip is the one they jump to; a
        time that comes twice is the first of the two."""
        wall = datetime.combine(day, at)
        if self.name:
            return wall.replace(tzinfo=zone(self.name)).astimezone(UTC)
        return wall.astimezone(UTC)

    def local(self, moment: datetime) -> datetime:
        return moment.astimezone(zone(self.name) if self.name else None)

    def due(self, due: Due) -> datetime:
        """When it turns overdue: at its time, or without one when its day is over."""
        if due.at is None:
            return self.moment(due.on + timedelta(days=1), time())
        return self.moment(due.on, due.at)

    def read(self, text: str, now: datetime) -> Due:
        """A day, and perhaps a time, as a person or an app writes it."""
        words = text.strip().lower()
        if "t" in words and _DAY.match(words):
            words = words.replace("t", " ", 1)
        day, _, at = words.partition(" ")
        today = self.local(now).date()
        relative = _RELATIVE.fullmatch(day)
        try:
            if relative:
                on = today + timedelta(days=int(relative[1]))
            elif day in ("today", "tomorrow"):
                on = today + timedelta(days=day == "tomorrow")
            elif _DAY.fullmatch(day):
                on = date.fromisoformat(day)
            else:
                raise ValueError
            when = time.fromisoformat(at.strip().upper()) if at.strip() else None
        except (ValueError, OverflowError):
            raise InvalidInput(f"{text!r} is not a date; {_HOW}") from None
        if when is not None and when.tzinfo is not None:  # a moment: read it on this clock
            local = self.local(datetime.combine(on, when))
            on, when = local.date(), local.time()
        if not 2000 <= on.year <= 2200:
            raise InvalidInput(f"{text!r} is too far away; {_HOW}")
        return Due(on, when.replace(second=0, microsecond=0, tzinfo=None) if when else None)


def of(tx: ReadTx) -> Clock:
    """The clock dates are meant on: the workspace's, else the server's, else this machine's."""
    return Clock(tx.time_zone() or get_settings().time_zone)
