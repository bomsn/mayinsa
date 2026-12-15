"""The local tool-call log: one JSON line per MCP tool call a local server answers.

What evaluating this service needs and a user can read: which tool, when, how long it
took, whether it failed (the error's kind), how much it returned, and what a budget or
cap left out (rules held back, pages to follow, items or history not shown). Never what
memory says: no summary, body, query, hint or argument value, only the names of the
arguments a call gave. The hosted server logs through its own logging instead.

Every session of every agent on this machine appends to the same file, so a line is
written whole under an OS lock beside the file, and the file is rotated at a size cap
under the same lock (``calls.jsonl`` -> ``calls.1.jsonl`` -> ... ; the oldest goes).
Logging serves the user, never the call: it waits for the lock only briefly, and any
failure to write is skipped, said once in the server's log, never raised.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .. import oslock
from ..models import (
    BoardActionResult,
    BoardView,
    ContextPack,
    GetResult,
    HandoffActionResult,
    HandoffList,
    ItemPage,
    RememberResult,
    SearchResult,
)

FILE = "calls.jsonl"
MAX_BYTES = 1_048_576  # a file this large is rotated (about 4,000 calls)
KEEP = 3  # rotated files kept beside the current one
_LOCK_WAIT = 0.25  # seconds; a call never waits on its log longer than this

logger = logging.getLogger(__name__)
_warned: set[str] = set()  # kinds of failure already said (once each, per process)


def _warn(path: Path, error: Exception) -> None:
    """Say each kind of failure once: a passing lock contention must not hide a later
    full disk or a permission problem."""
    kind = type(error).__name__
    if kind not in _warned:
        _warned.add(kind)
        logger.warning("the tool-call log %s can't be written (%s: %s); calls go on, that "
                       "line unlogged", path, kind, error)


def counts(result: Any) -> dict[str, Any]:
    """What a result returned and what it left out, as numbers (never its text)."""
    if isinstance(result, ContextPack):
        return {"rules": len(result.pinned), "held_back": result.meta.held_back,
                "records": sum(len(d.items) for d in result.digests),
                "matches": len(result.matches), "references": len(result.references),
                "board": len(result.board), "handoffs": len(result.handoffs),
                "truncated": result.meta.truncated,
                "rendered_tokens": result.meta.rendered_tokens}
    if isinstance(result, BoardView):
        return {"items": len(result.items), "active": result.active,
                "stale": result.stale, "blocked": result.blocked}
    if isinstance(result, BoardActionResult):
        return {"action": result.action, "stage": result.stage}
    if isinstance(result, HandoffList):
        return {"notes": len(result.notes), "unread": result.unread}
    if isinstance(result, HandoffActionResult):
        return {"action": result.action, "already_acked": result.already_acked}
    if isinstance(result, ItemPage):
        return {"total": result.total, "returned": result.returned,
                "more": result.next_cursor is not None,
                "hidden": sum((result.hidden or {}).values())}
    if isinstance(result, SearchResult):
        return {"returned": result.returned, "more": result.more}
    if isinstance(result, GetResult):
        return {"items": len(result.items), "errors": len(result.errors),
                "not_shown": len(result.not_shown),
                "history_omitted": sum(d.history_omitted for d in result.items)}
    if isinstance(result, RememberResult):
        return {"status": result.status.value, "similar": len(result.similar)}
    if isinstance(result, list) and all(isinstance(r, RememberResult) for r in result):
        return {"entries": len(result),
                "statuses": dict(sorted(Counter(r.status.value for r in result).items()))}
    if isinstance(result, dict) and "forgotten" in result:
        return {"forgotten": bool(result["forgotten"])}
    if isinstance(result, list) and all(isinstance(r, dict) and "slug" in r for r in result):
        return {"projects": len(result)}
    return {}


class CallLog:
    def __init__(self, folder: Path) -> None:
        self.path = folder / FILE
        self._lock = threading.Lock()  # this process's threads; the OS lock: other processes

    def record(self, entry: dict[str, Any]) -> None:
        line = json.dumps({"at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                           **entry}, sort_keys=True, ensure_ascii=False) + "\n"
        # one deadline for both locks: calls of one session queue on the thread lock
        # first, and each must give up within _LOCK_WAIT of starting, not of its turn
        deadline = time.monotonic() + _LOCK_WAIT
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)  # the lock file lives here
            if not self._lock.acquire(timeout=_LOCK_WAIT):
                raise TimeoutError("this session's other calls held the call log")
            try:
                left = max(0.0, deadline - time.monotonic())
                with oslock.exclusive(f"{self.path}.lock", wait=left) as held:
                    if not held:
                        raise TimeoutError("another session held the call log's lock")
                    if self.path.exists() and self.path.stat().st_size >= MAX_BYTES:
                        self._rotate()
                    with open(self.path, "a", encoding="utf-8", newline="\n") as f:
                        f.write(line)
            finally:
                self._lock.release()
        except Exception as e:  # noqa: BLE001 - a log line is never worth a failed call
            _warn(self.path, e)

    def _rotate(self) -> None:
        """The current file goes aside first: if that move fails (another program holds
        it open, as Windows refuses), nothing has moved, lines keep being appended to it,
        and the next call tries again. Then each older file moves one place up
        (os.replace overwrites the oldest, calls.<KEEP>), and the staged file becomes .1.
        A staged file a rotation left when a later move failed is finished first, never
        overwritten: its lines are older than the current file's, which then waits for
        the next call's rotation. A move that fails is said and left for the next call;
        the line being logged is written either way."""
        staged = self.path.with_name(self.path.name + ".rotating")
        try:
            if not staged.exists():
                os.replace(self.path, staged)
            for n in range(KEEP - 1, 0, -1):
                if self._rotated(n).exists():
                    os.replace(self._rotated(n), self._rotated(n + 1))
            os.replace(staged, self._rotated(1))
        except OSError as e:
            _warn(self.path, e)

    def _rotated(self, n: int) -> Path:
        return self.path.with_name(f"{self.path.stem}.{n}{self.path.suffix}")
