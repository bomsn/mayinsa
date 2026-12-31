"""Where the work stands: one memory for each place, replaced each time."""

from __future__ import annotations

from mayinsa.core import render, service


def _status(project: str, text: str, niche: str | None = None):
    return service.remember(project=project, niche=niche, type="status", content=text,
                            origin="agent", create_missing=niche is not None)


def test_where_the_work_stands_is_one_memory_replaced_each_time(project):
    first = _status(project, "The menu is printed. The website comes next.")
    second = _status(project, "The website is online. Photos come next.")
    assert (first.item, second.status.value) == (second.item, "updated")
    told = render.context(service.context(project))
    assert "The website is online." in told and "The menu is printed." not in told
    history = service.get_items([first.item], project=project, history=True).items[0].history
    assert [v.summary for v in history][0] == "The menu is printed. The website comes next."


def test_an_area_has_a_status_of_its_own(project):
    whole = _status(project, "The shop opens in May.").item
    site = _status(project, "The photos are missing.", niche="website").item
    assert site != whole
    assert _status(project, "The photos are in.", niche="website").item == site
    in_area = render.context(service.context(project, niche="website"))
    assert "The photos are in." in in_area and "The shop opens in May." in in_area
    assert "The photos" not in render.context(service.context(project))
