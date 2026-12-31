"""How often each MCP tool is called, per day, for the whole server.

Server-only. An old tool name may be removed only once nobody calls it, and a server's
own logs go with each deploy. A name and a number: never who called, nor with what.

A call only adds to a tally in memory (``tally``), so counting costs a call nothing and
never fails one.
"""

from __future__ import annotations

from datetime import UTC, datetime

from ..db import system_cursor, system_tx
from .tally import Tally


def _add(taken: dict) -> None:
    with system_tx() as cur:
        # in one order everywhere, so two processes never wait on each other's rows
        for (day, tool), (calls,) in sorted(taken.items()):
            cur.execute(
                "INSERT INTO fg_tool_calls (day, tool, calls) VALUES (%s, %s, %s) "
                "ON CONFLICT (day, tool) DO UPDATE SET calls = fg_tool_calls.calls + excluded.calls",
                (day, tool, calls))


tally = Tally(_add)


def count(tool: str) -> None:
    """One call, under the name the tool is published by."""
    tally.add((datetime.now(UTC).date().isoformat(), tool), 1)


def since(days: int) -> list[dict]:
    """Calls per tool over the last ``days`` days, today included, and the last day each
    was called."""
    with system_cursor() as cur:
        cur.execute(
            "SELECT tool, sum(calls)::bigint AS calls, max(day)::text AS last_day "
            "FROM fg_tool_calls WHERE day > (now() AT TIME ZONE 'UTC')::date - %s "
            "GROUP BY tool ORDER BY tool", (days,))
        return list(cur.fetchall())
