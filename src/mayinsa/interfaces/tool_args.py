"""What a tool is called with, as clients really send it, and what a tool says it does."""

from __future__ import annotations

from typing import Annotated

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import WithJsonSchema

from ..core import hygiene

# What a person allows once or for good, so each tool is exactly one of these: it reads; it adds;
# or it changes or takes away what is there, which keeping the old version doesn't make harmless.
READ = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
CHANGE = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)

# A number argument as a client may send it: some hosted clients fill every optional
# field with "" (hygiene.given), which means "not given", never a failed call.
Count = Annotated[int | str | None, WithJsonSchema({"type": "integer"})]


def count(value: Count, name: str, default: int | None = None) -> int | None:
    value = hygiene.given(value)
    if value is None:
        return default
    if isinstance(value, bool):
        raise ToolError(f"{name} must be a whole number")
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ToolError(f"{name} must be a whole number, not {value!r}") from None
