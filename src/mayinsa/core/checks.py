"""Is this still true? A memory can name the day it should be looked at again. From then on the
person is asked, and a yes moves the day: nothing is ever dropped for being old."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

from pydantic import BaseModel

from ..store import ReadTx, Row, get_store
from . import clock, hygiene, kinds, render

NEVER = "none"  # what a write says to stop being asked
LEAST_DAYS = 7
MOST = 200


def day(tx: ReadTx, given: str | None, kept: str | None = None) -> str | None:
    """The day a version carries: the one this write chooses, else the one it had."""
    given = hygiene.given(given)
    if given is None:
        return kept
    if given.strip().lower() == NEVER:
        return None
    return str(clock.of(tx).read(given, tx.now()).on)


class Check(BaseModel):
    """A memory whose day has come. ``again``: the day a yes moves it to."""

    id: str
    item: str
    item_no: int
    project: str
    project_title: str
    niche: str | None
    kind: str
    summary: str
    body: str | None
    client: str | None
    agent: str | None
    saved_at: datetime
    check_on: str
    since: datetime  # that day began
    again: str


class DueChecks(BaseModel):
    total: int
    checks: list[Check]


def _again(row: Row, here: clock.Clock, today: date) -> str:
    """As long from now as that day was from the one it was chosen on."""
    waited = date.fromisoformat(row["check_on"]) - here.local(row["chosen_at"]).date()
    return str(today + max(waited, timedelta(days=LEAST_DAYS)))


def due(limit: int = MOST, project: str | None = None) -> DueChecks:
    """What to ask the person about today, in one project or all of them, whatever has waited
    longest first."""
    with get_store().read() as tx:
        here = clock.of(tx)
        today = here.local(tx.now()).date()
        rows = tx.due_checks(str(today), [*kinds.FINISHED_STATUSES, "proposed"], limit, project)
    return DueChecks(total=rows[0]["total"] if rows else 0, checks=[Check(
        item=f"{r['project']}#{r['item_no']}", summary=r["content"], again=_again(r, here, today),
        since=here.moment(date.fromisoformat(r["check_on"]), time()),
        **{c: r[c] for c in ("id", "item_no", "project", "project_title", "niche", "kind", "body",
                             "client", "agent", "saved_at", "check_on")}) for r in rows])


def render_due(found: DueChecks) -> str:
    """For the command line: each with the command that says yes."""
    if not found.total:
        return "Nothing to check today."
    out = [f"Still true? ({found.total})"]
    for c in found.checks:
        out += [f"{c.item}: {render.clip(c.summary, 300)}",
                f'  yes: update "{c.item}" --check-on {c.again}   '
                f'stop asking: update "{c.item}" --check-on {NEVER}']
    if found.total > len(found.checks):
        out.append(f"{found.total - len(found.checks)} more after these.")
    return "\n".join(out)
