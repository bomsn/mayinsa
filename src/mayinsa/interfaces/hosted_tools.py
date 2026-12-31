"""The hosted MCP server, and what it adds around each tool: it is counted, timed under its own
name, and a failure is said in plain words."""

from __future__ import annotations

import functools
import inspect
from collections.abc import Callable
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from .. import metering, names
from ..core import faults, tool_calls
from . import notices
from .plain_schema import PlainServer


def hosted_server(instructions: str) -> PlainServer:
    """The server apps connect to. The tools never change while it runs, so it offers nothing to
    listen for: offered (the SDK's default), every connected app would hold a request open for
    hours, and LIMIT_CONCURRENCY of them leave no room for anybody else."""
    return PlainServer(names.APP, instructions=instructions, version=names.release(),
                       subscriptions=False)


def hosted(name: str, fn: Callable) -> Callable:
    """The tool as a hosted server publishes it, under ``name``.

    The words of an unexpected error stay here: a database repeats the text it failed on,
    and an outage must not read as an empty memory. Refusals are ToolErrors already, written
    for whoever asked, and pass through."""
    @functools.wraps(fn)
    async def tool(**kwargs: Any) -> Any:
        tool_calls.count(name)
        meter = metering.current()
        if meter is not None:
            meter.tool = name
        try:
            return await fn(**kwargs)
        except ToolError:
            raise
        except Exception as error:  # allow-broad: every failure is counted and answered
            away = faults.is_database_away(error)
            faults.report(faults.Fault.DATABASE_AWAY if away else faults.Fault.TOOL, error)
            if meter is not None:
                meter.failed = True
            raise ToolError(f"Unavailable: {notices.UNAVAILABLE.line}" if away else
                            f"ServerError: {notices.FAILED.line}") from None

    tool.__signature__ = inspect.signature(fn, eval_str=True)
    return tool
