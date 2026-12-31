"""Each tool's answer, with what an extension has for the calling app added at its end."""

from __future__ import annotations

import functools
import inspect
from collections.abc import Callable
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from .. import extensions
from ..core import faults, writer
from . import turns


def with_more(name: str, fn: Callable, project_of: Callable[[str | None], str]) -> Callable:
    """``project_of``: the project a call means, as the tools themselves find it. context()
    brings all of it itself."""
    if name == "context":
        return fn

    @functools.wraps(fn)
    async def tool(**kwargs: Any) -> str:
        answer = await fn(**kwargs)
        try:
            project = project_of(kwargs.get("project"))
        except ToolError:  # a call that names an item by its id needs no project
            return answer
        told = await turns.in_thread(for_the_app, project, name)
        return "\n\n".join([answer, *told])

    tool.__signature__ = inspect.signature(fn, eval_str=True)
    return tool


def for_the_app(project: str | None, tool: str) -> list[str]:
    if not project or writer.current().is_owner:
        return []
    told: list[str] = []
    for each in extensions.installed():
        try:
            told.extend(each.after_answer(project, tool))  # what came before a failure stays
        except Exception as e:  # allow-broad: what it would be added to is done, and has to be said
            faults.report(faults.Fault.GIVEN, e)
    return told
