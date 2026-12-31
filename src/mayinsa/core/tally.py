"""Counts kept in memory and written out once a minute: tool calls, timings and faults.

Counting must cost a request nothing and never fail one, so a count only touches memory.
The server writes every tally out while it runs and once more when it stops. A write that
fails counts nothing as written, so the next one carries it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from collections.abc import AsyncIterator, Callable, Hashable

from .. import names
from ..config import get_settings

EVERY_SECONDS = 60
# A tally that is never written out (local mode, a database that stays away) stays small:
# past this many different keys, new ones are not taken.
MOST_KEYS = 2_000

logger = logging.getLogger(names.APP)

Amounts = tuple[int, ...]


class Tally:
    """Amounts added up under a key until ``write`` has stored them."""

    def __init__(self, write: Callable[[dict[Hashable, Amounts]], None]) -> None:
        self._write = write
        self._waiting: dict[Hashable, Amounts] = {}
        self._lock = threading.Lock()
        self._writing = threading.Lock()  # one write at a time, or two would carry the same counts

    def add(self, key: Hashable, *amounts: int) -> None:
        with self._lock:
            before = self._waiting.get(key)
            if before is not None:
                self._waiting[key] = tuple(a + b for a, b in zip(before, amounts, strict=True))
            elif len(self._waiting) < MOST_KEYS:
                self._waiting[key] = amounts

    def waiting(self) -> dict[Hashable, Amounts]:
        with self._lock:
            return dict(self._waiting)

    def write_out(self) -> None:
        with self._writing:
            taken = self.waiting()
            if not taken:
                return
            self._write(taken)
            with self._lock:
                for key, amounts in taken.items():
                    left = tuple(a - b for a, b in zip(self._waiting[key], amounts, strict=True))
                    if any(left):
                        self._waiting[key] = left
                    else:
                        del self._waiting[key]


def write_all(*tallies: Tally) -> None:
    """Write each one out; what cannot be written now waits for the next time. A SQLite
    file has no place for them: its server keeps them in memory."""
    if get_settings().uses_sqlite:
        return
    import psycopg

    for tally in tallies:
        try:
            tally.write_out()
        except psycopg.Error as e:  # said, and the counts wait for the next minute
            logger.warning("counts could not be written yet: %s", type(e).__name__)


async def _keep_writing(tallies: tuple[Tally, ...]) -> None:
    while True:
        await asyncio.sleep(EVERY_SECONDS)
        await asyncio.to_thread(write_all, *tallies)


@contextlib.asynccontextmanager
async def written_out(*tallies: Tally) -> AsyncIterator[None]:
    """Write the tallies out while the server runs, and what is left when it stops."""
    writing = asyncio.create_task(_keep_writing(tallies))
    try:
        yield
    finally:
        writing.cancel()
        write_all(*tallies)  # here and not in a thread: a process that is exiting starts none
