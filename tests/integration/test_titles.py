"""A memory's title: written by whoever saves it, never by the server, and never left
behind on words it no longer describes."""

from __future__ import annotations

import json

import pytest

from mayinsa.core import markdown, render, service, transfer
from mayinsa.identity import Caller, acting_as
from tests.sql import fetch_all, fetch_one

LONG = ("Refunds are paid back to the original card within 30 days of purchase, and support "
        "never offers store credit in their place.")
APP = Caller(actor="user:7", client="claude-code/2.1")


@pytest.fixture
def p(project):
    service.create_type(project, "policy", kind="rule", subject_keys=["topic"])
    service.create_type(project, "finding", kind="note")
    return project


def _save(p, text=LONG, *, type="policy", topic="refunds", origin="user", **kw):
    meta = {"topic": topic} if type == "policy" else {}
    with acting_as(APP):
        return service.remember(project=p, niche=None, type=type, content=text, metadata=meta,
                                origin=origin, **kw)


def _update(p, item, *, origin="user", **kw):
    with acting_as(APP):
        return service.update(item, project=p, origin=origin, **kw)


def _title(memory_id: str) -> str | None:
    return fetch_one("SELECT title FROM fg_memories WHERE id = %s", (memory_id,))["title"]


def test_a_title_is_kept_as_written_and_shown_when_the_item_is_read(p):
    saved = _save(p, title="  Refunds go back \n to the card  ")
    assert _title(saved.id) == "Refunds go back to the card"  # one line, spaces tidied
    detail = render.get(service.get_items([saved.item], project=p))
    assert f"\nTitle: Refunds go back to the card\nSummary: {LONG}" in detail


def test_a_long_rule_without_a_title_is_saved_and_asks_for_one(p):
    saved = _save(p, body="Chargebacks cost more than refunds.", said="back to the card, 30 days")
    assert saved.status.value == "stored" and _title(saved.id) is None
    assert [n.code for n in saved.notes] == ["no_title"]
    assert "title=<the whole point as a sentence of at most 80 characters>" in saved.note
    # one that fits in a title's room needs none; a finding is scanned by its title just the same
    assert _save(p, "Prices are shown with tax.", topic="tax", body="It is the law.",
                 said="with tax, always").notes == []
    assert [n.code for n in _save(p, LONG, type="finding").notes] == ["no_title"]


def test_a_title_the_store_cant_use_is_refused_in_words(p):
    too_long = _save(p, title="t" * 81)
    assert too_long.status.value == "rejected" and "81 chars > limit 80" in too_long.reason
    secret = _save(p, title="key sk-" + "a1B2" * 12)
    assert secret.status.value == "rejected"
    assert _save(p, title="t" * 80).status.value == "stored"


def test_a_title_never_outlives_the_words_it_describes(p):
    first = _save(p, title="Refunds go back to the card")
    # a change that leaves the text alone keeps it
    moved = _update(p, first.item, body="Chargebacks cost more.")
    assert _title(moved.id) == "Refunds go back to the card"
    # new wording drops it, and says so; a title given with the new words is taken
    reworded = _update(p, first.item, content=LONG.replace("30 days", "14 days"))
    assert _title(reworded.id) is None
    assert "its old title went with the old wording" in reworded.note
    both = _update(p, first.item, content=LONG.replace("30 days", "10 days"), title="Ten days")
    assert _title(both.id) == "Ten days"
    # the same through a later save under the same key
    corrected = _save(p, LONG.replace("30 days", "60 days"))
    assert corrected.item == first.item and _title(corrected.id) is None
    retitled = _save(p, LONG.replace("30 days", "60 days"), title="Sixty days")
    assert retitled.item == first.item and _title(retitled.id) == "Sixty days"
    # restating it without a title loses nothing, and writes nothing
    again = _save(p, LONG.replace("30 days", "60 days"))
    assert (again.status.value, again.id) == ("deduped", retitled.id)


def test_a_title_alone_is_a_change_and_an_empty_one_takes_it_off(p):
    saved = _save(p)
    named = _update(p, saved.item, title="Refund window")
    assert named.status.value == "updated" and named.id != saved.id
    assert _update(p, saved.item, title="Refund window").status.value == "deduped"
    bare = _update(p, saved.item, title="")
    assert bare.status.value == "updated" and _title(bare.id) is None
    told = [r["title"] for r in fetch_all(
        "SELECT title FROM fg_memories WHERE id = ANY(%s::uuid[]) ORDER BY recorded_at, id",
        ([saved.id, named.id, bare.id],))]
    assert sorted(told, key=str) == ["None", "None", "Refund window"] or told.count(None) == 2


def test_an_app_that_changes_only_the_title_hears_what_the_rule_still_says(p):
    """It takes the new title for the change; every other app goes on following the text."""
    rule = _save(p, "Use American spelling.", said="color, please")
    for change in ({"title": "Write colour, the British way"}, {"said": "write colour"}):
        done = _update(p, rule.item, **change)
        [note] = [n.text for n in done.notes if n.code == "text_stays"]
        assert 'It still says "Use American spelling.".' in note and "content=" in note
    for change in ({"content": "Use British spelling."}, {"title": ""}, {"metadata": {"by": "Emma"}}):
        assert "text_stays" not in [n.code for n in _update(p, rule.item, **change).notes]
    fact = _save(p, "Two offices use American spelling.", type="finding")
    assert _update(p, fact.item, title="Two offices").notes == []


def test_adding_what_a_save_asked_for_is_no_change_of_the_rule(p):
    rule = _save(p)
    assert {"no_title", "no_words"} <= {n.code for n in rule.notes}
    for asked in ({"title": "Refunds go back to the card"}, {"said": "money back, never credit"}):
        assert "text_stays" not in [n.code for n in _update(p, rule.item, **asked).notes]


def test_an_app_never_renames_a_rule_the_user_set(p):
    """A title stands in for the rule: renaming it could make a rule read as its opposite."""
    rule = _save(p, title="Refunds go back to the card")
    for refused in (_update(p, rule.item, origin="agent", title="Store credit only"),
                    _update(p, rule.item, origin=None, title=""),
                    _save(p, origin="agent", title="Store credit only")):
        assert refused.status.value == "rejected" and "is a rule the user set" in refused.reason
    assert _title(rule.id) == "Refunds go back to the card"


def test_a_confirmed_suggestion_brings_its_own_title(p):
    rule = _save(p, title="Refunds go back to the card")
    changed = LONG.replace("30 days", "45 days")
    waiting = _save(p, changed, origin="agent", title="Forty-five days to refund")
    assert waiting.item != rule.item and _title(waiting.id) == "Forty-five days to refund"
    yes = _update(p, waiting.item, status="active")
    assert yes.item == rule.item and _title(yes.id) == "Forty-five days to refund"
    # the user's own words for it win over the suggestion's
    other = _save(p, LONG.replace("30 days", "50 days"), origin="agent", title="Fifty")
    said = _update(p, other.item, status="active", title="Fifty days, card only")
    assert said.item == rule.item and _title(said.id) == "Fifty days, card only"


def test_one_call_saving_several_takes_a_title_for_each(p):
    with acting_as(APP):
        saved = service.remember_many(p, [
            {"type": "policy", "content": LONG, "metadata": {"topic": "refunds"},
             "title": "Refund window", "origin": "user"},
            {"type": "finding", "content": "Most refunds come in the first week.",
             "title": "When refunds come"}])
    assert [_title(r.id) for r in saved] == ["Refund window", "When refunds come"]


def test_a_title_survives_an_export(p):
    saved = _save(p, title="Refund window")
    lines = list(transfer.export([p]).iter_lines())
    [version] = [r for r in map(json.loads, lines) if r["record"] == "version"]
    assert version["title"] == "Refund window"
    page = next(text for path, text in markdown.tree([json.loads(x) for x in lines]).items()
                if path.endswith(f"/{saved.item[1:]}.md"))
    assert 'title: "Refund window"' in page

    header = json.loads(lines[0]) | {"data_steps": list(transfer.shipped_data_steps())}
    lines[0] = json.dumps(header)
    transfer.import_(lines, replace=True)
    assert _title(saved.id) == "Refund window"
