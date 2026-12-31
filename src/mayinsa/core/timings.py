"""How long each route takes and how many queries it makes, per hour. Server-only.

Kept as counts per step of time, so the slowest calls can be told from the usual ones
without storing a single request. A route as the code names it, and numbers: never an
address, never who asked.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from ..db import system_cursor, system_tx
from ..metering import Meter
from .tally import Tally

# A call is counted under the first step it fits in; the last one takes what is slower.
STEPS_MS = (10, 25, 50, 100, 200, 300, 500, 1_000, 3_000, 10_000, 3_600_000)
KEEP_DAYS = 14
SLOW_MS = 1_000  # one of the steps


def _write(taken: dict) -> None:
    with system_tx() as cur:
        # in one order everywhere, so two processes never wait on each other's rows
        for (hour, route, within_ms), (calls, failed, ms, queries) in sorted(taken.items()):
            cur.execute(
                "INSERT INTO fg_route_times (hour, route, within_ms, calls, failed, ms, queries) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (hour, route, within_ms) DO UPDATE "
                "SET calls = fg_route_times.calls + excluded.calls, "
                "failed = fg_route_times.failed + excluded.failed, "
                "ms = fg_route_times.ms + excluded.ms, "
                "queries = fg_route_times.queries + excluded.queries",
                (hour, route, within_ms, calls, failed, ms, queries))
        cur.execute("DELETE FROM fg_route_times WHERE hour < %s",
                    (datetime.now(UTC) - timedelta(days=KEEP_DAYS),))


tally = Tally(_write)


def record(meter: Meter) -> None:
    ms = meter.ms()
    within = next((step for step in STEPS_MS if ms <= step), STEPS_MS[-1])
    hour = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    tally.add((hour, meter.route(), within), 1, int(meter.failed), ms, meter.queries)


def by_hour(hours: int) -> dict[str, dict[str, int]]:
    """How many calls each of the last ``hours`` had, how many failed on our side, and how
    many took longer than ``SLOW_MS``."""
    with system_cursor() as cur:
        cur.execute(
            "SELECT to_char(hour AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24') AS hour, "
            "sum(calls)::bigint AS calls, sum(failed)::bigint AS failed, "
            "COALESCE(sum(calls) FILTER (WHERE within_ms > %s), 0)::bigint AS slow "
            "FROM fg_route_times WHERE hour > now() - make_interval(hours => %s) GROUP BY 1",
            (SLOW_MS, hours))
        return {r.pop("hour"): r for r in cur.fetchall()}


def slowest(hours: int, *, fewest_calls: int = 1) -> list[dict]:
    """Every route called in the last ``hours``, slowest first: its calls, how many failed
    on our side, the time 95 of 100 calls stayed within, and queries per call."""
    with system_cursor() as cur:
        cur.execute(
            """
            WITH steps AS (
                SELECT route, within_ms, sum(calls) AS calls, sum(failed) AS failed,
                       sum(ms) AS ms, sum(queries) AS queries
                FROM fg_route_times WHERE hour > now() - make_interval(hours => %s)
                GROUP BY route, within_ms),
            running AS (
                SELECT *, sum(calls) OVER (PARTITION BY route ORDER BY within_ms) AS so_far,
                       sum(calls) OVER (PARTITION BY route) AS total FROM steps)
            SELECT route, max(total)::bigint AS calls, sum(failed)::bigint AS failed,
                   min(within_ms) FILTER (WHERE so_far >= 0.95 * total) AS within_ms,
                   round(sum(ms) / max(total))::bigint AS average_ms,
                   round(sum(queries) / max(total), 1)::float8 AS queries
            FROM running GROUP BY route HAVING max(total) >= %s
            ORDER BY within_ms DESC, average_ms DESC, route
            """, (hours, fewest_calls))
        return list(cur.fetchall())
