"""The MCP server over stdio, for a client on this machine (the CLI's ``mcp`` command).

A client (Claude Code, Codex, ...) starts one process per session and talks to it over
stdin/stdout; the SDK keeps stdout for protocol messages only (anything else written
to it while serving goes to stderr), and logs go to stderr. The store is this
machine's SQLite file unless ``DATABASE_URL`` in the data folder's config.env names
another, a team's Postgres.

The store is prepared (``local.startup``: both migration stages, under the lock every
local client takes) on a thread while the server already answers the handshake; a
tool call waits for it, and after a failure the next call tries again. Until it
succeeds, every tool call says why, so the agent can tell the user instead of the client
showing a server that died at launch.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

from .. import config, names
from ..config import get_settings
from ..core import taxonomy
from ..core.errors import InvalidInput
from ..local import binding, startup
from ..local.calls import CallLog
from ..local.paths import store_label
from .mcp_server import Local, Readiness, build_mcp

logger = logging.getLogger(f"{names.APP}.stdio")


def _prepare(first: bool) -> str | None:
    try:
        prepared = startup.prepare(wait=startup.WAIT_SECONDS if first
                                   else startup.RETRY_WAIT_SECONDS, on_wait=logger.info)
    except Exception as e:  # noqa: BLE001 - answered to the agent, in words, by every tool
        logger.error("the store is not ready: %s", e, exc_info=True)
        return str(e) or type(e).__name__
    if prepared.applied:
        logger.info("migrated %s: %s", prepared.database, ", ".join(prepared.applied))
    for line in prepared.problems:
        logger.warning(line)
    return None


def serve(*, agent: str | None = None, niche: str | None = None) -> None:
    agent_slug = None
    if agent is not None:
        try:
            agent_slug = taxonomy.slugify_agent(agent)
        except InvalidInput as e:
            raise InvalidInput(f"--agent {agent!r} is invalid: {e}") from e
    niche_path = None
    if niche is not None:
        try:
            niche_path = taxonomy.validate_niche_path(niche)
        except InvalidInput as e:
            raise InvalidInput(f"--niche {niche!r} is invalid: {e}") from e
    config.enter_local_mode()
    try:
        settings = get_settings()
    except Exception as e:  # noqa: BLE001 - every tool call says why (prepare reads them again)
        settings, unreadable = None, e
    logging.basicConfig(level=settings.log_level if settings else "INFO", stream=sys.stderr,
                        format="%(levelname)s %(name)s: %(message)s")
    if sys.stdin.isatty():  # a person ran it by hand: an agent client is what talks to it
        print(f"{names.APP} mcp serves memory over stdio to an agent client (Claude Code, "
              "Codex), which starts it itself; see docs/ops/connecting.md to set one up. "
              "Ctrl-C stops it.", file=sys.stderr)
    if settings is not None:
        logger.info("store: %s", store_label(settings))
        if agent_slug or niche_path:
            logger.info("identity: agent=%s niche=%s", agent_slug, niche_path)
        for problem in settings.problems:
            logger.warning("setting: %s", problem)
        from ..local.paths import local_warnings
        from ..store import sqlite_path

        file = sqlite_path(settings.database_url)
        for warning in local_warnings(Path(file)) if file else []:
            logger.warning("store location: %s: %s", file, warning)
    else:
        logger.error("the settings can't be read: %s", unreadable)
    bound = binding.find()
    if bound.error:
        logger.warning("project binding: %s", bound.error)
    ready = Readiness(_prepare)
    ready.start()  # the first attempt runs while the client completes the handshake
    log = (CallLog(Path(settings.data_dir))
           if settings is not None and settings.call_log and settings.data_dir else None)
    build_mcp(Local(locate=binding.find, ready=ready, calls=log,
                    agent=agent_slug, niche=niche_path)).run("stdio")
