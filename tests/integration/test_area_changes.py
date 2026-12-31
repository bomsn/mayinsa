"""Renaming and moving an area: what is in it goes along, and its old names still lead to it."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from typer.testing import CliRunner

from mayinsa.core import service, transfer
from mayinsa.core.errors import InvalidInput, NotFound
from mayinsa.identity import Caller, acting_as
from mayinsa.interfaces.cli import app
from tests.sql import fetch_all, tx


def _areas(project: str) -> dict[str, tuple]:
    """Each area's path: what it is called, the area above it and the paths it had."""
    return {r["slug"]: (r["title"], r["up"], json.loads(r["old_paths"])
                        if isinstance(r["old_paths"], str) else r["old_paths"])
            for r in fetch_all(
                "SELECT n.slug, n.title, up.slug AS up, n.old_paths FROM fg_niches n "
                "LEFT JOIN fg_niches up ON up.id = n.parent_id "
                "WHERE n.project_id = (SELECT id FROM fg_projects WHERE slug = %s)", (project,))}


def _save(project: str, niche: str | None, content: str, **more):
    return service.remember(**{"project": project, "niche": niche, "type": "research", "origin": "user",
                               "content": content} | more)


def _where(project: str, item: str) -> str | None:
    return service.get_items([item], project=project).items[0].niche


@pytest.fixture()
def shop(project):
    """Website, with Checkout (which has Coupons) and Blog in it, and Office beside it."""
    website = service.add_area(project, "Website").slug
    checkout = service.add_area(project, "Checkout", above=website).slug
    service.add_area(project, "Coupons", above=checkout)
    service.add_area(project, "Blog", above=website)
    service.add_area(project, "Office")
    _save(project, "website/checkout/coupons", "One coupon for each order.")
    return project


def test_a_new_name_moves_everything_below_and_changes_nothing_else(shop):
    before = {r["id"]: r["niche_id"] for r in fetch_all("SELECT id, niche_id FROM fg_memories")}
    assert service.change_area(shop, "website", title="Online shop").model_dump() == {
        "slug": "online-shop", "title": "Online shop"}
    assert _areas(shop) == {
        "online-shop": ("Online shop", None, ["website"]),
        "online-shop/checkout": ("Checkout", "online-shop", ["website/checkout"]),
        "online-shop/checkout/coupons": ("Coupons", "online-shop/checkout",
                                         ["website/checkout/coupons"]),
        "online-shop/blog": ("Blog", "online-shop", ["website/blog"]),
        "office": ("Office", None, [])}
    assert before == {r["id"]: r["niche_id"] for r in fetch_all("SELECT id, niche_id FROM fg_memories")}


def test_it_moves_under_another_area_and_back_to_the_top(shop):
    assert service.change_area(shop, "website/checkout", above="office").slug == "office/checkout"
    areas = _areas(shop)
    assert areas["office/checkout"] == ("Checkout", "office", ["website/checkout"])
    assert areas["office/checkout/coupons"][1:] == ("office/checkout", ["website/checkout/coupons"])
    assert service.change_area(shop, "office/checkout", above="/", title="Till").slug == "till"
    assert _areas(shop)["till"] == ("Till", None, ["website/checkout", "office/checkout"])


def test_other_words_for_the_same_name_change_only_the_words(shop):
    service.change_area(shop, "office", title="OFFICE")
    assert _areas(shop)["office"] == ("OFFICE", None, [])


def test_an_old_path_leads_there_however_an_app_uses_it(shop):
    rule = _save(shop, "website", "Prices end in 9.", type="decision", metadata={"topic": "prices"})
    service.change_area(shop, "website", title="Shop")
    old = "website/checkout/coupons"
    pack = service.context(shop, niche=old)
    assert pack.scope.niche == "shop/checkout/coupons"
    assert [r.item for r in pack.pinned if r.item == rule.item] == [rule.item]
    assert "One coupon" in str(service.list_items(shop, niche="website").items)
    assert service.search(shop, "coupon", niche=old).returned == 1
    saved = _save(shop, "website/checkout", "The till opens at nine.")
    assert _where(shop, saved.item) == "shop/checkout"
    moved = service.update(saved.item, project=shop, niche="website/blog", origin="user")
    assert _where(shop, moved.item) == "shop/blog"


def test_what_an_app_makes_under_an_old_path_is_made_in_the_new_place(shop):
    service.change_area(shop, "website", title="Shop")
    saved = _save(shop, "website/returns/abroad", "Returns take ten days.", create_missing=True)
    assert _where(shop, saved.item) == "shop/returns/abroad"
    assert "website" not in _areas(shop)
    service.change_area(shop, "shop/returns", above="office")
    again = _save(shop, "website/returns/abroad", "Say sorry first.")  # two moves ago
    assert _where(shop, again.item) == "office/returns/abroad"


def test_an_app_set_up_with_an_area_keeps_working_in_it(shop):
    service.change_area(shop, "website/checkout", title="Till", above="/")
    with acting_as(Caller(client="claude-code", default_project=shop,
                          default_niche="website/checkout")):
        assert service.context(shop).scope.niche == "till"
        saved = service.remember(project=shop, niche=None, type="research", content="Count it twice.")
    assert _where(shop, saved.item) == "till"


def test_an_area_wins_over_one_that_had_its_name(shop):
    service.change_area(shop, "website", title="Shop")
    assert service.add_area(shop, "Website").slug == "website"
    fresh = _save(shop, "website", "A new start.")
    assert _where(shop, fresh.item) == "website"
    assert _areas(shop)["website"] == ("Website", None, [])
    # what the new one doesn't have is still found where it went
    assert "One coupon" in str(service.list_items(shop, niche="website/checkout").items)
    service.change_area(shop, "website", title="Landing pages")
    areas = _areas(shop)
    assert areas["landing-pages"][2] == ["website"] and areas["shop"][2] == []
    assert service.context(shop, niche="website").scope.niche == "landing-pages"


def test_a_name_taken_back_is_not_an_old_one(shop):
    service.change_area(shop, "website", title="Shop")
    service.change_area(shop, "shop", title="Website")
    assert _areas(shop)["website"] == ("Website", None, ["shop"])
    assert _areas(shop)["website/blog"] == ("Blog", "website", ["shop/blog"])


@pytest.mark.parametrize("path, change, says", [
    ("website", {"above": "website/checkout"}, "inside itself"),
    ("website", {"above": "website"}, "inside itself"),
    ("website", {"title": "Office"}, "already has an area"),
    ("website/checkout", {"title": "Blog"}, "already has an area"),
    ("website", {"title": "!!!"}, "cannot derive"),
    ("website", {"title": "a" * 65}, "at most 64"),
    ("nowhere", {"title": "Here"}, "does not exist"),
    ("website", {"above": "nowhere"}, "does not exist"),
])
def test_what_can_not_be_is_refused_and_changes_nothing(shop, path, change, says):
    before = _areas(shop)
    with pytest.raises((InvalidInput, NotFound), match=says):
        service.change_area(shop, path, **change)
    assert _areas(shop) == before


def test_adding_one_refuses_a_name_that_is_there(shop):
    with pytest.raises(InvalidInput, match="already has an area"):
        service.add_area(shop, "Checkout", above="website")


def test_a_backup_carries_the_old_paths_and_an_older_one_has_none(shop):
    service.change_area(shop, "website", title="Shop")
    header, *rest = transfer.export([shop]).lines
    lines = [json.dumps({**json.loads(header), "data_steps": transfer.shipped_data_steps()}), *rest]
    before = _areas(shop)
    transfer.import_(lines, replace=True)
    assert _areas(shop) == before
    for wrong in (["Not A Path"], "website", None):
        broken = [json.dumps({**json.loads(x), "old_paths": wrong}) if '"record": "niche"' in x
                  or '"record":"niche"' in x else x for x in lines]
        assert broken != lines
        with pytest.raises(InvalidInput, match="old_paths"):
            transfer.import_(broken, replace=True)


@pytest.mark.postgres_only
def test_what_is_made_during_a_rename_ends_up_inside(shop):
    """An app adding an area below, at the very moment the one above it is renamed."""
    names = ["Shop", "Website"] * 4

    def rename() -> None:
        now = "website"
        for name in names:
            now = service.change_area(shop, now, title=name).slug

    def add(n: int) -> None:
        _save(shop, f"website/new-{n}/deeper", f"Entry number {n} of many.", create_missing=True)

    with ThreadPoolExecutor(5) as pool:
        for done in [pool.submit(rename), *(pool.submit(add, n) for n in range(24))]:
            done.result()
    areas = _areas(shop)
    assert all(up == (path.rpartition("/")[0] or None) for path, (_, up, _) in areas.items()), areas
    assert {f"website/new-{n}/deeper" for n in range(24)} <= set(areas)


def test_the_command_says_where_it_is_now(shop):
    run = CliRunner().invoke(app, ["change-area", shop, "website", "--title", "Online shop"])
    assert run.exit_code == 0 and "Online shop: now online-shop." in run.output
    run = CliRunner().invoke(app, ["change-area", shop, "online-shop/blog", "--inside", "/", "--json"])
    assert json.loads(run.output) == {"slug": "blog", "title": "Blog"}
    run = CliRunner().invoke(app, ["change-area", shop, "blog"])
    assert run.exit_code == 1 and "pass --title, --inside or both" in run.output


def test_areas_of_another_project_are_left_alone(shop, db):
    other = f"{shop}-b"
    service.create_project(other)
    try:
        service.add_area(other, "Website")
        service.change_area(shop, "website", title="Shop")
        assert _areas(other)["website"] == ("Website", None, [])
    finally:
        with tx() as cur:
            cur.execute("DELETE FROM fg_projects WHERE slug = %s", (other,))
