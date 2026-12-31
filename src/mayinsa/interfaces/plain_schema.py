"""The tools as a client lists them: what each takes, said once and without filler. Every app reads
the whole list in every conversation, so each word of it is paid for each time."""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import Tool


class PlainServer(MCPServer):
    async def list_tools(self) -> list[Tool]:
        return [tool.model_copy(update={"input_schema": plain(tool.input_schema)})
                for tool in await super().list_tools()]

    async def call_tool(self, name: str, arguments: dict[str, Any],
                        context: Context | None = None) -> Any:
        """An argument the tool doesn't have is refused by its name. The SDK drops it, and the
        app would believe a rule went into the area it named."""
        for tool in await super().list_tools():
            if tool.name == name:
                takes = tool.input_schema.get("properties", {})
                unknown = [each for each, value in arguments.items()
                           if each not in takes and value not in (None, "")]
                if unknown:
                    raise ToolError(f"InvalidInput: {name} doesn't take {', '.join(unknown)}. "
                                    f"It takes: {', '.join(takes)}. Nothing was done.")
        return await super().call_tool(name, arguments, context)


def plain(schema: dict[str, Any]) -> dict[str, Any]:
    """The same schema without a second name for each field, and with an argument that may be left
    out shown by its type alone. A call that sends null or "" for one is still understood."""
    out: dict[str, Any] = {}
    for key, value in schema.items():
        if key in ("properties", "$defs"):  # their keys are names, never words of the schema
            out[key] = {name: plain(each) for name, each in value.items()}
        elif key == "anyOf":
            given = [plain(each) for each in value if each != {"type": "null"}]
            out |= given[0] if len(given) == 1 else {"anyOf": given}
        elif key == "items" and isinstance(value, dict):
            out[key] = plain(value)
        elif not (key == "title" or (key, value) in (("default", None), ("additionalProperties", True))):
            out[key] = value
    return out
