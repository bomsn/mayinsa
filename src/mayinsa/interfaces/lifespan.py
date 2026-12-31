"""What the server starts before its first request and stops after its last."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import anyio
import psycopg
from fastapi import FastAPI

from .. import names
from ..config import get_settings
from ..core import faults, tally, timings, tool_calls
from ..core.errors import MemError
from ..migrate import check_schema_compatible
from ..relevance.base import get_backend
from ..store.postgres import text_locale_warning

logger = logging.getLogger(names.APP)


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    # The web server's own line per request repeats the address: a password link's token, a
    # project's name. Said here, because it sets up its logging after the app is made.
    logging.getLogger("uvicorn.access").disabled = True
    # Bound the DB-connection footprint: every request offloads to this executor via
    # asyncio.to_thread, and each worker thread holds one Postgres connection. Capping
    # it protects the SHARED Postgres (max_connections) from a request burst.
    loop = asyncio.get_running_loop()
    executor = ThreadPoolExecutor(max_workers=settings.max_workers, thread_name_prefix=f"{names.APP}-db")
    loop.set_default_executor(executor)
    anyio.to_thread.current_default_thread_limiter().total_tokens = settings.max_workers
    try:
        await asyncio.to_thread(check_schema_compatible, strict=False)
        # pg_trgm's prefilter depends on the database's locale; a SQLite store
        # prefilters with the same Python the core scores with.
        if not settings.uses_sqlite:
            locale_problem = await asyncio.to_thread(text_locale_warning)
            if locale_problem:
                logger.warning(locale_problem)
            await asyncio.to_thread(get_backend(settings).warm)
    except (psycopg.Error, sqlite3.Error, MemError, OSError, RuntimeError) as e:
        faults.report(faults.Fault.START_CHECK, e)  # a diagnostic must not block boot
    try:
        async with contextlib.AsyncExitStack() as stack:
            await stack.enter_async_context(tally.written_out(
                tool_calls.tally, timings.tally, faults.tally))
            await stack.enter_async_context(app.state.mcp.session_manager.run())
            await stack.enter_async_context(app.state.closed_door.session_manager.run())
            yield
    finally:
        executor.shutdown(wait=False)
