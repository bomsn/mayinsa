"""An exclusive lock on a file beside a SQLite database, held by one process at a time.

The OS releases it when the holder closes the file or dies, so a crashed run never
leaves a lock someone has to delete by hand (a lock *file* that merely exists would).
It serializes work between processes (a local startup's migrations, a post-deploy run)
without touching the database's own write lock, which live writers keep taking.
"""

from __future__ import annotations

import contextlib
import os
import time
from collections.abc import Iterator

_POLL_SECONDS = 0.05


def _try_lock(handle) -> bool:
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock(handle) -> None:
    if os.name == "nt":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextlib.contextmanager
def exclusive(path: str, wait: float = 0.0) -> Iterator[bool]:
    """Whether this process holds the lock on ``path``, waiting up to ``wait`` seconds
    for another holder to let it go (0: don't wait)."""
    with open(path, "a+b") as handle:
        deadline = time.monotonic() + wait
        held = _try_lock(handle)
        while not held and time.monotonic() < deadline:
            time.sleep(_POLL_SECONDS)
            held = _try_lock(handle)
        if not held:
            yield False
            return
        try:
            yield True
        finally:
            _unlock(handle)
