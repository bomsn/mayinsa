"""How much one workspace may hold. The server's settings say it for everybody, unless an
extension answers for each: one that sells more room, for example.

Only what adds is ever refused. Reading, changing, taking away and downloading always work.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .. import extensions, identity
from ..config import get_settings
from ..store import WriteTx
from . import refs
from .errors import InvalidInput

NEARLY = 80  # percent
_FILLING = 8237655  # what is done one at a time in a workspace (store/spelling.py)


@dataclass(frozen=True)
class Limits:
    """0: there is no limit of that kind."""

    projects: int
    memories: int
    apps: int
    text_bytes: int = 0
    # Memories that still go in once it is full, so that no app is cut off in the middle of
    # something its person was not told about yet.
    over: int = 0
    # What somebody can do who has reached one, as a sentence of its own. An app reads it, so it
    # states and doesn't sell: the app stores refuse a tool that advertises.
    more: str = ""
    # Told by the save that got there: False when most of it is used, True when all of it is.
    filling_up: Callable[[bool], None] | None = field(default=None, compare=False)


def of(workspace_id: str, cur: Any = None) -> Limits:
    """An answer that cannot be had is an error, never a smaller or a larger limit. ``cur``:
    that of whoever is in the middle of something."""
    for each in extensions.installed():
        if (limits := each.limits(workspace_id, cur)) is not None:
            return limits
    said = get_settings()
    return Limits(said.quota_max_projects, said.quota_max_memories, said.quota_max_agent_keys)


def _full(what: str, less: str, limits: Limits) -> InvalidInput:
    return InvalidInput(f"There is no room left: all {what} are in use. {less}"
                        f"{f'. {limits.more}' if limits.more else ''}")


def room_for_memories(tx: WriteTx, more: int = 1) -> None:
    """Held until the write ends, so two that save at once can't both take the last place."""
    caller = identity.current()
    if not (caller and caller.workspace_id):
        return
    limits = of(caller.workspace_id)
    if not (limits.memories or limits.text_bytes):
        return
    tx.one_at_a_time(_FILLING, caller.workspace_id)
    if limits.memories:
        used = tx.count_memories_in_use()
        if used + more > limits.memories + limits.over:
            raise _full(f"{limits.memories:,} memories", "Delete some you no longer need", limits)
        for full, percent in ((False, NEARLY), (True, 100)):
            if limits.filling_up and 100 * used < percent * limits.memories <= 100 * (used + more):
                limits.filling_up(full)
    if limits.text_bytes and tx.count_text_bytes() >= limits.text_bytes:
        raise _full(f"{limits.text_bytes / 1_000_000:g} MB of text",
                    "Delete some long memories you no longer need", limits)


def room_for_a_project(tx: WriteTx) -> None:
    caller = identity.current()
    if not (caller and caller.workspace_id):
        return
    limits = of(caller.workspace_id)
    if not limits.projects:
        return
    tx.one_at_a_time(_FILLING, caller.workspace_id)
    if tx.count_projects(exclude_slug=refs.GLOBAL_SLUG) >= limits.projects:
        raise _full(f"{limits.projects:,} projects", "Delete one you no longer need", limits)
