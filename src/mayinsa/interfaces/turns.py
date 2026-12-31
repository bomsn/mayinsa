"""A turn on one of the server's few threads (`MAX_WORKERS`). One workspace never holds more
than half of them, so somebody with a slow request, or many at once, holds up themselves and
nobody else. Whoever waits here holds no thread meanwhile."""

from __future__ import annotations

import asyncio
import contextlib
import weakref
from collections.abc import AsyncIterator, Callable
from typing import Any, TypeVar

from .. import identity
from ..config import get_settings

T = TypeVar("T")

# Each server of a process has a loop of its own, and a turn belongs to one.
_turns: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, weakref.WeakValueDictionary[str, asyncio.Semaphore]
] = weakref.WeakKeyDictionary()


@contextlib.asynccontextmanager
async def turn(workspace_id: str | None) -> AsyncIterator[None]:
    """For everything done meanwhile. Never one inside another: both would count."""
    if workspace_id is None:  # a server without accounts has nobody else to hold up
        yield
        return
    here = _turns.setdefault(asyncio.get_running_loop(), weakref.WeakValueDictionary())
    mine = here.get(workspace_id)
    if mine is None:
        mine = here[workspace_id] = asyncio.Semaphore(max(1, get_settings().max_workers // 2))
    async with mine:
        yield


async def in_thread(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """A core call off the event loop, in its workspace's turn."""
    caller = identity.current()
    async with turn(caller.workspace_id if caller else None):
        return await asyncio.to_thread(fn, *args, **kwargs)
