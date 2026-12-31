"""The day a memory should be looked at again: written, carried, asked about, moved."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from typer.testing import CliRunner

from mayinsa.core import clock, service
from mayinsa.core.errors import InvalidInput
from mayinsa.interfaces.cli import app
from mayinsa.store import get_store
from tests.sql import fetch_all, tx


def _day(days: int) -> str:
    """That many days from today, on the clock the store goes by."""
    with get_store().read() as read:
        return str(clock.of(read).local(read.now()).date() + timedelta(days=days))


def _save(project: str, content: str = "The free plan holds 25 projects.", **more):
    return service.remember(**{"project": project, "niche": None, "type": "decision",
                               "content": content, "origin": "user",
                               "metadata": {"topic": "plans"}} | more)


def _day_of(project: str, item: str) -> str | None:
    return service.get_items([item], project=project).items[0].check_on


def _due(project: str) -> list:
    here = service.due_checks(project=project)
    assert here.checks == [c for c in service.due_checks().checks if c.project == project]
    assert here.total == len(here.checks)
    return here.checks


def _written(project: str, days_ago: int) -> None:
    """As if everything in the project had been saved that long ago."""
    then = datetime.now(UTC) - timedelta(days=days_ago)
    with tx() as cur:
        cur.execute("UPDATE fg_memories SET recorded_at = %s WHERE project_id = "
                    "(SELECT id FROM fg_projects WHERE slug = %s)", (then, project))


def test_it_is_kept_as_a_day_and_every_later_version_carries_it(project):
    item = _save(project, check_on="+90d").item
    assert _day_of(project, item) == _day(90)
    service.update(item, project=project, body="Decided with the first customers.", origin="user")
    assert _day_of(project, item) == _day(90)
    _save(project, "The free plan holds 30 projects.")  # corrected through its key
    assert _day_of(project, item) == _day(90)
    service.update(item, project=project, check_on="2027-03-01", origin="user")
    assert _day_of(project, item) == "2027-03-01"
    service.update(item, project=project, check_on="", origin="user")  # not given
    assert _day_of(project, item) == "2027-03-01"
    service.update(item, project=project, check_on="none", origin="user")
    assert _day_of(project, item) is None


def test_saving_the_same_again_with_a_day_adds_the_day(project):
    first = _save(project)
    again = _save(project, check_on="+30d")
    assert (again.status.value, again.item) == ("updated", first.item)
    assert _day_of(project, first.item) == _day(30)
    assert _save(project, check_on="+30d").status.value == "deduped"
    assert _save(project).status.value == "deduped"


def test_what_is_not_a_day_is_refused(project):
    item = _save(project).item
    with pytest.raises(InvalidInput, match="is not a date"):
        service.update(item, project=project, check_on="next spring", origin="user")
    with pytest.raises(InvalidInput, match="is not a date"):
        _save(project, "Another one.", metadata={"topic": "other"}, check_on="soon")
    assert len(fetch_all("SELECT m.id FROM fg_memories m JOIN fg_projects p "
                         "ON p.id = m.project_id WHERE p.slug = %s", (project,))) == 1


def test_an_app_cannot_change_the_day_of_a_rule_the_person_set(project):
    item = _save(project, check_on="+30d").item
    refused = service.update(item, project=project, check_on="none", origin="agent")
    assert refused.status.value == "rejected"
    assert _save(project, check_on="+300d", origin="agent").status.value == "rejected"
    assert _day_of(project, item) == _day(30)


def test_a_suggestion_put_in_force_keeps_its_day(project):
    rule = _save(project).item
    suggested = _save(project, "The free plan holds 10 projects.", origin="agent", check_on="+60d")
    service.update(suggested.item, project=project, status="active", origin="user")
    assert _day_of(project, rule) == _day(60)


def test_only_what_is_due_and_still_in_use_is_asked_about(project):
    due = _save(project, check_on="today").item
    late = _save(project, "Beans cost 9 euros.", metadata={"topic": "beans"}, check_on=_day(-3)).item
    _save(project, "Open at seven.", metadata={"topic": "hours"}, check_on="tomorrow")
    _save(project, "Closed on Mondays.", metadata={"topic": "mondays"})
    _save(project, "Close at noon.", metadata={"topic": "noon"}, check_on="today", origin="agent")
    retired = _save(project, "Sell cakes.", metadata={"topic": "cakes"}, check_on="today").item
    service.update(retired, project=project, status="retired", origin="user")
    gone = _save(project, "Sell tea.", metadata={"topic": "tea"}, check_on="today").item
    service.forget(gone, project=project)
    assert [c.item for c in _due(project)] == [f"{project}{late}", f"{project}{due}"]


def test_a_yes_asks_again_after_as_long_as_before(project):
    item = _save(project, check_on="today").item
    _written(project, 90)
    [due] = _due(project)
    assert due.again == _day(90)
    service.update(item, project=project, body="Reworded today.", origin="user")
    assert _due(project)[0].again == _day(90)  # from the day it was chosen, not the last edit
    service.update(item, project=project, check_on=due.again, origin="user")
    assert not _due(project) and _day_of(project, item) == _day(90)


def test_a_later_choice_counts_from_the_day_it_was_made(project):
    item = _save(project, check_on="+400d").item
    _written(project, 100)
    service.update(item, project=project, check_on="+10d", origin="user")
    _written(project, 10)  # the choice was made ten days ago, the memory is far older
    with tx() as cur:
        cur.execute("UPDATE fg_memories SET recorded_at = %s WHERE superseded_by_id IS NOT NULL "
                    "AND project_id = (SELECT id FROM fg_projects WHERE slug = %s)",
                    (datetime.now(UTC) - timedelta(days=110), project))
        cur.execute("UPDATE fg_memories SET check_on = %s WHERE superseded_by_id IS NULL "
                    "AND project_id = (SELECT id FROM fg_projects WHERE slug = %s)",
                    (_day(0), project))
    assert _due(project)[0].again == _day(10)


def test_a_yes_never_asks_again_within_a_week(project):
    _save(project, check_on="today")
    assert _due(project)[0].again == _day(7)


def test_a_forgotten_memory_comes_back_with_its_day(project):
    item = _save(project, check_on="+30d").item
    service.forget(item, project=project)
    service.reinstate(item, project=project)
    assert _day_of(project, item) == _day(30)


def test_the_command_line_asks_and_takes_the_answer(project):
    _save(project, check_on="today")
    _written(project, 30)
    said = CliRunner().invoke(app, ["checks"], env={"COLUMNS": "200"})
    assert said.exit_code == 0, said.output
    assert f'update "{project}#1" --check-on {_day(30)}' in said.output
    answered = CliRunner().invoke(app, ["update", f"{project}#1", "--check-on", _day(30)])
    assert answered.exit_code == 0, answered.output
    left = json.loads(CliRunner().invoke(app, ["checks", "--json"]).output)
    assert not [c for c in left["checks"] if c["project"] == project]
    assert _day_of(project, "#1") == _day(30)
