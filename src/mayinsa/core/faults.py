"""Failures the server carried on after, and those it could not, counted by name.

Some work must never fail a call: noting when a key was last used, counting an attempt.
When such work fails, nobody sees it, so each place reports it here under a name from one
fixed list; an extension has a list of its own.

What is kept: the name, the type of the error, the place in the code, the route and the
release. Never the message, because a database repeats the text it failed on, and never a
variable, a body or a header.
"""

from __future__ import annotations

import enum
import logging
import os
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import TracebackType

from .. import metering, names
from ..db import system_cursor, system_tx
from .tally import Tally

KEEP_DAYS = 14
SAID_EVERY_SECONDS = 60

logger = logging.getLogger(names.APP)
_PACKAGE = Path(__file__).resolve().parents[1]
_said: dict[tuple[str, str], float] = {}


class Fault(enum.StrEnum):
    """Every failure that can be reported. The first three reached somebody."""

    REQUEST = "request failed"
    TOOL = "tool failed"
    DATABASE_AWAY = "database unavailable"
    BATCH_ENTRY = "one entry of a batch failed"
    KEY_SEEN = "last use of an app not noted"
    SHOWN = "shown memories not noted"
    GIVEN = "what an app was given not noted"
    LIMIT_NOT_COUNTED = "request limit not counted"
    START_CHECK = "check at the start failed"
    EMBEDDING = "embedding failed"
    COMPACTION = "tidying old versions failed"
    MAIL = "email not sent"
    ROUND = "background round of an extension failed"


def is_database_away(error: BaseException | None) -> bool:
    """Whether the database could not be reached, or did not answer in time. Its own word
    for a bad query or a refused row is a fault of ours and not this."""
    psycopg = sys.modules.get("psycopg")
    if psycopg is None:  # never loaded: the memory is in a file, and nothing is far away
        return False
    look, seen = [error], set()
    while look:
        error = look.pop()
        if error is None or id(error) in seen:
            continue
        if isinstance(error, (psycopg.OperationalError, psycopg.InterfaceError)):
            return True
        seen.add(id(error))
        look += [error.__cause__, error.__context__]
        if isinstance(error, BaseExceptionGroup):
            look += error.exceptions
    return False


def _place(trace: TracebackType | None) -> str:
    """The deepest of our own lines the error passed through."""
    place = "unknown"
    while trace is not None:
        code = trace.tb_frame.f_code
        path = Path(code.co_filename)
        if path.is_relative_to(_PACKAGE):
            place = f"{path.relative_to(_PACKAGE).as_posix()}:{trace.tb_lineno} {code.co_name}"
        trace = trace.tb_next
    return place


def _write(taken: dict) -> None:
    with system_tx() as cur:
        for (hour, fault, error, place, route, release), (times,) in sorted(taken.items()):
            cur.execute(
                "INSERT INTO fg_faults (hour, fault, error, place, route, release, times) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (hour, fault, error, place, route, release) "
                "DO UPDATE SET times = fg_faults.times + excluded.times",
                (hour, fault, error, place, route, release, times))
        cur.execute("DELETE FROM fg_faults WHERE hour < %s",
                    (datetime.now(UTC) - timedelta(days=KEEP_DAYS),))


tally = Tally(_write)


def report(fault: enum.StrEnum, error: BaseException) -> None:
    """Count a failure, and say it in the log once a minute at most. Never raises."""
    meter = metering.current()
    kind, place = type(error).__name__, _place(error.__traceback__)
    hour = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    tally.add((hour, str(fault), kind, place, meter.route() if meter else "",
               os.environ.get("RELEASE") or ""), 1)
    now = time.monotonic()
    if now - _said.get((fault, kind), -SAID_EVERY_SECONDS) >= SAID_EVERY_SECONDS:
        _said[fault, kind] = now
        logger.warning("%s: %s at %s", fault, kind, place)


def by_hour(hours: int) -> dict[str, dict[str, int]]:
    """How often each failure happened in each of the last ``hours``."""
    out: dict[str, dict[str, int]] = {}
    with system_cursor() as cur:
        cur.execute(
            "SELECT to_char(hour AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24') AS hour, fault, "
            "sum(times)::bigint AS times FROM fg_faults "
            "WHERE hour > now() - make_interval(hours => %s) GROUP BY 1, 2", (hours,))
        for row in cur.fetchall():
            out.setdefault(row["hour"], {})[row["fault"]] = row["times"]
    return out


def recent(hours: int) -> list[dict]:
    """What went wrong in the last ``hours``, most often first."""
    with system_cursor() as cur:
        cur.execute(
            "SELECT fault, error, place, route, release, sum(times)::bigint AS times, "
            "max(hour) AS last_hour FROM fg_faults WHERE hour > now() - make_interval(hours => %s) "
            "GROUP BY fault, error, place, route, release "
            "ORDER BY times DESC, fault, error, place, route, release", (hours,))
        return list(cur.fetchall())
