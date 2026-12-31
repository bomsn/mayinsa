"""A correction reaches what it corrects, or somebody hears that it did not."""

from __future__ import annotations

import threading

import pytest

from mayinsa.core import render, service, transfer
from mayinsa.core.errors import InvalidInput

TRY = "Try either the post or the first reply for the link."
IN_POST = "Put the link in the post itself."


def _rule(project, text, **more):
    return service.remember(project=project, type="decision", content=text,
                            **{"niche": None, "origin": "user", **more})


@pytest.fixture()
def p(project):
    for area in ("support", "sales"):
        service.create_niche(project, area)
    return project


def _in_force(project, area=None) -> dict[str, str]:
    return {i.item: i.text for i in service.context(project, niche=area).pinned}


def test_the_pack_says_which_of_two_holds(p):
    _rule(p, TRY)
    assert render.IF_THEY_DISAGREE not in render.context(service.context(p))
    _rule(p, IN_POST)
    assert render.IF_THEY_DISAGREE in render.context(service.context(p))


# ------------------------------------------------------- one key, several areas


def test_two_areas_keep_their_own_rule_under_one_key(p):
    calm = _rule(p, "Use a formal tone for refunds.", niche="support", metadata={"topic": "tone"})
    demo = _rule(p, "Use casual language in demos.", niche="sales", metadata={"topic": "tone"})
    assert demo.status.value == "stored"
    _rule(p, "Apologise first, then explain.", niche="support", metadata={"topic": "tone"})
    assert _in_force(p, "support") == {calm.item: "Apologise first, then explain."}
    assert _in_force(p, "sales") == {demo.item: "Use casual language in demos."}
    # for the whole project it is neither of the two
    all_of_it = _rule(p, "Never shout.", metadata={"topic": "tone"})
    assert all_of_it.status.value == "stored"
    # from then on each place corrects its own
    again = _rule(p, "Never shout, and never whisper.", metadata={"topic": "tone"})
    assert again.item == all_of_it.item
    assert _rule(p, "Demos are casual.", niche="sales", metadata={"topic": "tone"}).item == demo.item


def test_one_place_never_holds_two_under_one_key(p):
    calm = _rule(p, "Use a formal tone.", niche="support", metadata={"topic": "tone"})
    demo = _rule(p, "Use casual language.", niche="sales", metadata={"topic": "tone"})
    with pytest.raises(InvalidInput, match=f"{calm.item} already holds"):
        service.update(demo.item, project=p, niche="support", origin="user")
    service.forget(calm.item, project=p)
    moved = service.update(demo.item, project=p, niche="support", origin="user")
    assert moved.item == demo.item
    with pytest.raises(InvalidInput, match="saved again since"):
        service.reinstate(calm.item, project=p)


def test_the_same_key_saved_twice_at_once_is_still_one_rule(p):
    ready, items = threading.Barrier(4), []

    def save(n):
        ready.wait()
        items.append(_rule(p, f"Reply within {n} hours.", niche="support",
                           metadata={"topic": "replies"}).item)

    threads = [threading.Thread(target=save, args=(n,)) for n in range(1, 5)]
    [t.start() for t in threads], [t.join() for t in threads]
    assert len(items) == 4 and len(set(items)) == 1 and len(_in_force(p, "support")) == 1


def test_areas_with_one_key_survive_a_move_to_another_store(p):
    for area in ("support", "sales"):
        _rule(p, f"The tone of {area}.", niche=area, metadata={"topic": "tone"})
    lines = transfer.export([p]).lines
    transfer.import_(lines, projects=[p], replace=True)
    assert [set(_in_force(p, area).values()) for area in ("support", "sales")] == [
        {"The tone of support."}, {"The tone of sales."}]


# ------------------------------------------------------- words written for older ones


def test_new_words_never_land_on_a_version_nobody_showed_their_writer(p):
    first = _rule(p, "Refunds over 100 dollars need approval.")
    second = service.update(first.id, project=p, content="Refunds over 200 dollars need approval.",
                            origin="user")
    late = service.update(first.id, project=p, content="Refunds need a receipt.", origin="user")
    assert late.status.value == "rejected"
    assert "Refunds over 200 dollars need approval." in late.reason and first.item in late.reason
    assert _in_force(p) == {first.item: "Refunds over 200 dollars need approval."}
    # a change that left the words alone took nothing from under anybody
    third = service.update(second.id, project=p, check_on="+30d", origin="user")
    assert third.id != second.id
    # its number means whatever it says now, and an old id still finds it for anything else
    assert service.update(second.id, project=p, body="Fraud in May.", origin="user").item == first.item
    assert service.update(first.id, project=p, check_on="+60d", origin="user").followed_to


def test_new_words_for_an_item_that_was_merged_never_change_the_other_one(p):
    old, new = _rule(p, TRY), _rule(p, IN_POST)
    service.update(old.item, project=p, merged_into=new.item, origin="user")
    late = service.update(old.item, project=p, content="Try the first reply again.", origin="user")
    assert late.status.value == "rejected" and IN_POST in late.reason
    assert _in_force(p) == {new.item: IN_POST}
