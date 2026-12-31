"""Whose rule is it? An app says whether the user stated a rule. When it says nothing the
rule is the app's own idea and waits for the user's yes, whichever way it comes in. The
person at the browser or the command line is the user."""

from __future__ import annotations

import pytest

from mayinsa.core import render, service
from mayinsa.identity import Caller, acting_as
from tests.sql import fetch_one

APPS = [Caller(actor="user:7", client="claude-code/2.1"),
        Caller(actor="user:7", client="claude-code/2.1", agent="support-bot"),
        Caller(actor="user:7"),  # an app that gives no name is still an app
        # a named agent is an app whatever it runs through
        Caller(actor="local", client=render.CLI_CLIENT, agent="support-bot")]
PEOPLE = [None, Caller(actor="user:7", client=render.DASHBOARD_CLIENT),
          Caller(actor="local", client=render.CLI_CLIENT)]
SAID = 'if the user told you this themselves, send it again with origin="user"'


@pytest.fixture
def p(project):
    service.create_type(project, "policy", kind="rule", subject_keys=["topic"])
    service.create_type(project, "finding", kind="note")
    return project


def _save(p, caller, text="Prices are shown with tax.", *, type="policy", topic="tax", **kw):
    with acting_as(caller):
        return service.remember(project=p, niche=None, type=type, content=text,
                                metadata={"topic": topic} if type == "policy" else {}, **kw)


def _update(p, caller, item, **kw):
    with acting_as(caller):
        return service.update(item, project=p, **kw)


def _row(memory_id):
    return fetch_one("SELECT status, origin, content FROM fg_memories WHERE id = %s", (memory_id,))


def _live(p, item):
    return service.get_items([item], project=p).items[0]


def _applies(p, item) -> bool:
    return item in {i.item for i in service.context(p).pinned}


@pytest.mark.parametrize("app", APPS)
def test_what_an_app_saves_without_saying_whose_it_is_waits(p, app):
    saved = _save(p, app)
    assert (_row(saved.id)["status"], _row(saved.id)["origin"]) == ("proposed", "agent")
    assert not _applies(p, saved.item)
    assert "waiting for the user's yes" in saved.note and SAID in saved.note
    # it can't put its own idea in force by asking for that either
    pushed = _save(p, app, "Tax is hidden.", topic="other", status="active")
    assert pushed.status.value == "rejected" and SAID in pushed.reason


@pytest.mark.parametrize("app", APPS)
def test_what_the_user_told_an_app_is_in_force_at_once(p, app):
    saved = _save(p, app, origin="user")
    assert (_row(saved.id)["status"], _row(saved.id)["origin"]) == ("active", "user")
    assert _applies(p, saved.item)


@pytest.mark.parametrize("person", PEOPLE)
def test_what_a_person_types_is_theirs(p, person):
    saved = _save(p, person)
    assert (_row(saved.id)["status"], _row(saved.id)["origin"]) == ("active", "user")
    reworded = _update(p, person, saved.item, content="Prices are shown with tax and shipping.")
    assert reworded.status.value == "updated" and _applies(p, saved.item)


@pytest.mark.parametrize("app", APPS)
def test_an_app_that_says_nothing_cant_turn_its_own_suggestion_on(p, app):
    waiting = _save(p, app)
    refused = _update(p, app, waiting.item, status="active")
    assert refused.status.value == "rejected" and SAID in refused.reason
    assert _live(p, waiting.item).status == "proposed"
    # saying it again is not the user saying it
    assert _save(p, app).status.value == "deduped" and not _applies(p, waiting.item)
    # once the user said yes, the app says so
    agreed = _update(p, app, waiting.item, status="active", origin="user")
    assert agreed.status.value == "updated" and _applies(p, waiting.item)
    assert _row(agreed.id)["origin"] == "user"


@pytest.mark.parametrize("app", APPS)
def test_an_app_that_says_nothing_cant_change_what_the_user_set(p, app):
    rule = _save(p, None)
    other = _save(p, None, "Invoices go out on the first.", topic="invoices")
    note = service.remember(project=p, niche=None, type="finding", content="Tax differs by state.")
    for change in ({"content": "Prices are shown without tax."}, {"status": "retired"},
                   {"body": "Probably for the EU."}, {"niche": "/", "subject": "vat"},
                   {"merged_into": other.item}):
        refused = _update(p, app, rule.item, **change)
        assert refused.status.value == "rejected", change
        assert "is a rule the user set" in refused.reason and SAID in refused.reason
    kept = _live(p, rule.item)
    assert (kept.summary, kept.status, kept.body, kept.id) == (
        "Prices are shown with tax.", "active", None, rule.id)
    # a different rule for the same key waits beside it, and the user's stays in force
    beside = _save(p, app, "Prices are shown without tax.")
    assert beside.item != rule.item and _live(p, beside.item).status == "proposed"
    assert _applies(p, rule.item) and not _applies(p, beside.item)
    # what isn't a rule is anyone's to keep up to date
    fixed = _update(p, app, note.item, content="Tax differs by state and by county.")
    assert fixed.status.value == "updated"


@pytest.mark.parametrize("app", APPS)
def test_a_rule_the_user_retired_stays_retired(p, app):
    rule = _save(p, None)
    service.update(rule.item, project=p, status="retired")
    refused = _update(p, app, rule.item, status="active")
    assert refused.status.value == "rejected" and "the user retired" in refused.reason
    assert _save(p, app).status.value == "deduped"  # saying it again adds nothing to it
    assert _live(p, rule.item).status == "retired"


def test_a_correction_the_user_makes_in_one_app_is_the_rule_in_every_app(p):
    first = _save(p, APPS[0], origin="user")
    corrected = _save(p, Caller(actor="user:7", client="chatgpt/1.0"),
                      "Prices are shown with tax and shipping.", origin="user")
    assert corrected.item == first.item
    with acting_as(APPS[0]):
        [rule] = [i for i in service.context(p).pinned if i.item == first.item]
    assert rule.text == "Prices are shown with tax and shipping." and rule.origin == "user"
