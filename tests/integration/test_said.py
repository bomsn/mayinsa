"""The person's own words, kept beside what an app made of them: written, carried, cleared,
shown to who opens the memory, and never the app's to change."""

from __future__ import annotations

import pytest

from mayinsa import identity
from mayinsa.core import hygiene, render, service
from tests.integration.provenance import saved_on

_APP = identity.Caller(actor="user:7", client="claude-code/2.0.14 (cli)")
_WORDS = "no, prices always WITH tax pls!! nobody likes a surprise at the till"


def _save(project: str, content: str = "Show every price with tax included.", **more):
    with identity.acting_as(_APP):
        return service.remember(**{"project": project, "niche": None, "type": "decision",
                                   "content": content, "origin": "user", "said": _WORDS,
                                   "metadata": {"topic": "prices"}} | more)


def _update(project: str, item: str, **more):
    with identity.acting_as(_APP):
        return service.update(item, project=project, **({"origin": "user"} | more))


def _said(project: str, item: str) -> str | None:
    return service.get_items([item], project=project).items[0].said


def _codes(result) -> list[str | None]:
    return [n.code for n in result.notes]


def test_the_words_are_kept_as_written_and_shown_with_their_day(project):
    saved = _save(project, body="A surprise at the till loses the sale.")
    assert saved.status.value == "stored" and saved.notes == []
    opened = render.get(service.get_items([saved.item], project=project))
    assert f"In the person's own words ({saved_on(saved.id)}):\n{_WORDS}\nBody:\n" in opened
    # a pack and a search stay as short as before
    assert "nobody likes" not in render.context(service.context(project))
    assert service.search(project, "nobody likes").items == []


def test_every_later_version_carries_them_until_new_ones_are_given(project):
    item = _save(project).item
    first = service.get_items([item], project=project).items[0].said_at
    _update(project, item, body="Asked for twice.")
    assert _said(project, item) == _WORDS
    assert service.get_items([item], project=project).items[0].said_at == first
    _save(project, "Show every price with tax, in euros.", said="with tax, and in euros")
    assert _said(project, item) == "with tax, and in euros"
    _update(project, item, said="")
    assert _said(project, item) is None


def test_a_rule_without_them_is_asked_for_them_once_it_says_something(project):
    bare = _save(project, said=None, body="Fair.")
    assert _codes(bare) == ["no_words"] and "said=" in bare.note
    assert _codes(_update(project, bare.item, said=_WORDS)) == []
    # words from before a change no longer show where the new wording comes from
    reworded = _update(project, bare.item, content="Show every price with tax, in euros.")
    assert _codes(reworded) == ["no_words"] and "from before this change" in reworded.note
    assert _said(project, bare.item) == _WORDS
    # an app's own idea has none, and neither has what the person types themselves
    assert "no_words" not in _codes(_save(project, "Round prices up.", said=None, origin="agent",
                                          metadata={"topic": "rounding"}))
    typed = service.remember(project=project, niche=None, type="decision", origin="user",
                             content="Ship on Fridays.", metadata={"topic": "shipping"},
                             body="Quiet day.")
    assert typed.notes == []


def test_an_app_can_not_change_what_the_person_said(project):
    item = _save(project).item
    refused = _save(project, said="something else", origin="agent")
    assert refused.status.value == "rejected" and "change what they said" in refused.reason
    assert _update(project, item, said="something else", origin="agent").status.value == "rejected"
    assert _said(project, item) == _WORDS


def test_a_suggestion_the_person_agrees_to_keeps_the_words_of_both(project):
    rule = _save(project)
    waiting = _save(project, "Show every price without tax.", origin="agent", said=None)
    assert waiting.item != rule.item
    agreed = _update(project, waiting.item, status="active")
    assert _said(project, agreed.item) == _WORDS


@pytest.mark.parametrize(("said", "why"), [
    ("a" * (hygiene.SAID_MAX_CHARS + 1), "said too long"),
    ("with\x00tax", "NUL"),
])
def test_what_can_not_be_kept_is_refused_with_the_reason(project, said, why):
    refused = _save(project, said=said)
    assert refused.status.value == "rejected" and why in refused.reason


def test_blank_words_are_none(project):
    assert _said(project, _save(project, said="  \n ").item) is None
