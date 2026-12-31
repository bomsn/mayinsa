"""Taking back a delete, on both stores."""

import pytest

from mayinsa.core import service
from mayinsa.core.errors import InvalidInput, NotFound


@pytest.fixture()
def p(project):
    service.create_niche(project, "shop/returns")
    return project


def _the_item(project, ref):
    return service.get_items([ref], project=project).items[0]


def test_a_deleted_memory_comes_back_whole_under_its_own_number(p):
    saved = service.remember(project=p, niche="shop/returns", type="idea",
                             content="Offer an exchange before a refund.",
                             body="Half of them only want another size.",
                             fields={"impact": 4, "effort": 2, "confidence": 3},
                             metadata={"season": "winter"})
    before = _the_item(p, saved.item)
    service.forget(saved.item, project=p)
    back = service.reinstate(saved.item, project=p, actor="sam@example.com")
    after = _the_item(p, saved.item)
    assert back.status.value == "updated" and after.id == back.id != before.id
    kept = ("item", "summary", "body", "niche", "type", "status", "origin", "fields", "metadata")
    assert [getattr(after, k) for k in kept] == [getattr(before, k) for k in kept]
    assert after.versions == 2  # that it was gone for a while stays in its history


def test_a_memory_that_is_still_there_is_left_alone(p):
    saved = service.remember(project=p, niche=None, type="idea", content="Print the label twice.")
    assert service.reinstate(saved.item, project=p).status.value == "deduped"
    assert _the_item(p, saved.item).versions == 1


def test_nothing_comes_back_beside_a_newer_copy_of_itself(p):
    rule = service.remember(project=p, niche=None, type="preference", subject="tone", origin="user",
                            content="Write like a person.")
    service.forget(rule.item, project=p)
    service.remember(project=p, niche=None, type="preference", subject="tone", origin="user",
                     content="Write like a friend.")
    with pytest.raises(InvalidInput, match="saved again since"):
        service.reinstate(rule.item, project=p)


def test_what_never_was_or_lives_on_elsewhere_cannot_come_back(p):
    a = service.remember(project=p, niche=None, type="idea", content="Send a postcard with every order.")
    b = service.remember(project=p, niche=None, type="idea", content="Add a thank-you card to each parcel.")
    service.update(a.item, project=p, merged_into=b.item)
    for ref in (a.item, "#9999"):
        with pytest.raises(NotFound):
            service.reinstate(ref, project=p)
