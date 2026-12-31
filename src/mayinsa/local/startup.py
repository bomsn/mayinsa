"""Bring a local store up to this build before serving it.

On a server, ``deploy.sh`` runs the two migration stages around a release. Locally
there is no deploy: every client process (one per agent session, plus the CLI) starts
on its own, possibly several at once and from different builds. So each start does
both stages itself, under one exclusive lock beside the database file:

1. refuse a database a newer build migrated (``check_schema_compatible(strict=True)``):
   clients upgrade one at a time, and an older one must not write a shape it doesn't
   know;
2. the schema stage (``migrate_sqlite.apply``: backed up first, write-locked);
3. the data stage (``post_deploy.run``: each step in its own transaction, recorded).

A second process starting meanwhile waits for the lock, then finds nothing to do, so
it never serves a store halfway through a step. A data step that fails is recorded
and retried by the next start (as on a server, it never stops the service).
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .. import migrate, migrate_sqlite, names, oslock, post_deploy
from ..config import get_settings
from ..store import sqlite_path
from . import paths

# How long a start waits for another process to finish preparing the same file. The
# whole schema on a new file takes well under a second; a long data step may take minutes.
WAIT_SECONDS = 120.0
# A later attempt (a stdio server's tool call after a failed start) waits less: it holds
# up an agent's call, and the client gives a call a minute (Codex: tool_timeout_sec 60).
RETRY_WAIT_SECONDS = 30.0


class StartupError(RuntimeError):
    """The store could not be prepared; the message says why and what to do."""


@dataclass
class Prepared:
    database: str  # the file, or "postgres" for a server store
    applied: list[str] = field(default_factory=list)  # schema versions this start applied
    data_steps: list[dict] = field(default_factory=list)  # post-deploy outcomes this start
    problems: list[str] = field(default_factory=list)  # recorded, not fatal


# How long a start waits quietly before saying it is waiting (a person at a terminal
# should never stare at nothing for two minutes).
SAY_AFTER_SECONDS = 2.0


def lock_path(database_path: str) -> str:
    return f"{database_path}.startup.lock"


def _holder(database_path: str) -> str:
    """Which process holds the start lock, as it wrote it when it took it."""
    try:
        pid = Path(f"{lock_path(database_path)}.pid").read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return f" (process {pid}, if it is still running)" if pid.isdigit() else ""


def prepare(wait: float = WAIT_SECONDS,
            on_wait: Callable[[str], None] | None = None) -> Prepared:
    """Make the configured store ready for this build. A Postgres store is the server's
    to migrate (``deploy.sh``); it is only checked. ``on_wait`` hears, once, that the
    start is waiting for another process."""
    settings = get_settings()
    path = sqlite_path(settings.database_url)
    if path is None:
        # DATABASE_URL in a shell often names some application's database: when that is
        # where the store came from, the way out comes first.
        generic = ""
        if settings.store_from_environment:
            way = ("add the line DATABASE_URL="
                   f"{paths.database_url(Path(settings.data_dir))} to "
                   f"{settings.own_env_path} (every local process reads it, and it wins over "
                   "the environment, whose DATABASE_URL stays your application's)"
                   if settings.data_dir and settings.own_env_path
                   else "unset DATABASE_URL in this shell")
            generic = (f"{settings.database_source} names this store; if it isn't your "
                       f"memory store, {way}, or unset DATABASE_URL. ")
        try:
            level, shipped = migrate.schema_levels()
        except Exception as e:  # noqa: BLE001 - the driver's words, the store named, no password
            raise StartupError(
                f"{generic}{paths.store_label(settings)} can't be reached ("
                + paths.masked(settings.database_url, f"{type(e).__name__}: {e}") + ")") from e
        if level == 0:
            # Likely some application's database (a DATABASE_URL exported for it): a
            # local client never migrates a server's database, and must not write there.
            raise StartupError(
                f"{generic}{paths.store_label(settings)} holds no {names.APP} tables, and a "
                "local client never migrates a server's database; if it isn't your memory "
                "store, name yours as DATABASE_URL (e.g. a sqlite:/// file) in "
                f"{settings.own_env_path or names.CONFIG_FILE + ' in the data folder'}, or "
                "unset that setting")
        if level < shipped:
            raise StartupError(
                f"{paths.store_label(settings)}: the store is at schema level {level}, "
                f"this release ({names.release()}) needs level {shipped}; run "
                f"`{names.APP} migrate` on the server")
        migrate.check_schema_compatible(strict=False)
        return Prepared(database="postgres")
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with contextlib.ExitStack() as stack:
        held = stack.enter_context(oslock.exclusive(lock_path(path),
                                                    wait=min(wait, SAY_AFTER_SECONDS)))
        if not held and wait > SAY_AFTER_SECONDS:
            if on_wait:
                on_wait(f"waiting for another process preparing {path}{_holder(path)}...")
            stack.close()
            held = stack.enter_context(oslock.exclusive(
                lock_path(path), wait=wait - SAY_AFTER_SECONDS))
        if not held:
            raise StartupError(
                f"another process{_holder(path)} has been preparing {path} for {int(wait)}s; "
                f"if none is running, a stuck process holds the lock file {lock_path(path)}")
        with contextlib.suppress(OSError):  # who to look for, if a start ever waits on us
            Path(f"{lock_path(path)}.pid").write_text(str(os.getpid()), encoding="utf-8")
        migrate.check_schema_compatible(strict=True)
        applied = migrate_sqlite.apply(path, settings)
        report = post_deploy.run()
    done = Prepared(database=path, applied=applied)
    if report["error"]:
        done.problems.append(f"data migrations: {report['error']}")
    for row in report["results"]:
        if row["status"] != post_deploy.ALREADY:
            done.data_steps.append(row)
        if row["status"] == post_deploy.FAILED:
            done.problems.append(f"data migration {row['id']} failed: {row['detail']} "
                                 "(retried at the next start)")
    return done
