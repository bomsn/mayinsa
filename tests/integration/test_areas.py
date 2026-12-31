"""An area names the one above it, on both stores, however the area came to be."""

from __future__ import annotations

import json
import uuid

import pytest

from mayinsa.core import service, transfer
from tests.sql import fetch_all, tx


def _tree(project: str) -> dict[str, str | None]:
    """Each area's path, with the path of the area it names as the one above."""
    return {r["slug"]: r["up"] for r in fetch_all(
        "SELECT n.slug, up.slug AS up FROM fg_niches n LEFT JOIN fg_niches up ON up.id = n.parent_id "
        "WHERE n.project_id = (SELECT id FROM fg_projects WHERE slug = %s)", (project,))}


_WHOLE = {"ops": None, "ops/shipping": "ops", "ops/shipping/abroad": "ops/shipping",
          "ops/billing": "ops", "opsx": None}


@pytest.fixture()
def named(db):
    slug = f"areas-{uuid.uuid4().hex[:8]}"
    yield slug
    _drop(slug)


def _drop(project: str) -> None:
    with tx() as cur:
        cur.execute("DELETE FROM fg_projects WHERE slug = %s", (project,))


def _file(project: str) -> list[str]:
    return list(transfer.export([project]).lines)


def _fill(project: str) -> None:
    service.create_project(project)
    service.remember(project=project, niche="ops/shipping/abroad", type="note", create_missing=True,
                     content="Use the blue form.")
    service.create_niche(project, "ops/billing")
    service.create_niche(project, "opsx")


def _found(project: str, niche: str) -> set[str]:
    lines = service.list_items(project, niche=niche).items
    known = ("Use the blue form.", "Bill on Fridays.", "Nothing to do with ops.")
    assert len(lines) == sum(any(text in line for text in known) for line in lines)
    return {text for text in known if any(text in line for line in lines)}


def test_writing_deep_links_every_area_to_the_one_above(named):
    _fill(named)
    assert _tree(named) == _WHOLE


def test_an_import_links_them_and_puts_back_one_the_file_leaves_out(named):
    _fill(named)
    lines = _file(named)
    assert not any("parent_id" in line for line in lines)
    without = [line for line in lines
               if not (json.loads(line).get("slug") == "ops/shipping" and '"niche"' in line)]
    assert len(without) == len(lines) - 1
    end = json.loads(without[-1])  # which counts the records before it
    [count] = [k for k in end if k.startswith("niche")]
    without[-1] = json.dumps({**end, count: end[count] - 1})
    for given in (lines, without):
        _drop(named)
        transfer.import_(given)
        assert _tree(named) == _WHOLE


def test_only_what_is_under_an_area_counts_as_under_it(named):
    """'opsx' begins like 'ops' and is not in it."""
    _fill(named)
    service.remember(project=named, niche="opsx", type="note", content="Nothing to do with ops.")
    service.remember(project=named, niche="ops/billing", type="note", content="Bill on Fridays.")
    assert _found(named, "ops") == {"Use the blue form.", "Bill on Fridays."}
    assert _found(named, "opsx") == {"Nothing to do with ops."}


