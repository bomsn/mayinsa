"""Presets: what a new project starts with, and the domain reads that come with it.

Every way a project comes into being must leave it ready for its first write, and a
project that records no preset has the claim checks of the types it holds.
"""

from __future__ import annotations

import threading
import time
import uuid

import pytest

from mayinsa import presets
from mayinsa.core import service
from mayinsa.core.errors import InvalidInput, NotFound
from tests.ledger import post
from tests.sql import fetch_all, fetch_one, separate_transaction, tx

_TYPE_COLUMNS = ("kind", "title", "surfacing_policy", "merge_mode", "subject_keys", "priority",
                 "digest_n", "char_limit", "content_schema", "description")


@pytest.fixture()
def new_slug(db):
    slug = f"test-{uuid.uuid4().hex[:10]}"
    yield slug
    with tx() as cur:
        cur.execute("DELETE FROM fg_projects WHERE slug = %s", (slug,))


def _types(slug: str) -> dict[str, dict]:
    rows = fetch_all(f"SELECT t.slug, {', '.join('t.' + c for c in _TYPE_COLUMNS)} "
                     "FROM fg_types t JOIN fg_projects p ON p.id = t.project_id "
                     "WHERE p.slug = %s", (slug,))
    return {r.pop("slug"): r for r in rows}


def _niches(slug: str) -> set[str]:
    return {r["slug"] for r in fetch_all(
        "SELECT n.slug FROM fg_niches n JOIN fg_projects p ON p.id = n.project_id "
        "WHERE p.slug = %s", (slug,))}


def _recorded(slug: str):
    return fetch_one("SELECT metadata FROM fg_projects WHERE slug = %s", (slug,))["metadata"]


def _expected(preset: presets.Preset) -> dict[str, dict]:
    from mayinsa.core.kinds import KIND_DEFAULTS

    return {t.slug: {"kind": t.kind, "title": t.title, "surfacing_policy": KIND_DEFAULTS[t.kind][0],
                     "merge_mode": t.merge_mode or KIND_DEFAULTS[t.kind][1],
                     "subject_keys": list(t.subject_keys),
                     "priority": t.priority, "digest_n": t.digest_n, "char_limit": t.char_limit,
                     "content_schema": t.content_schema, "description": t.description}
            for t in preset.types}


@pytest.mark.parametrize("create", [
    pytest.param(lambda s: service.create_project(s), id="create_project"),
    pytest.param(lambda s: service.remember(project=s, niche=None, type="idea",
                                            content="Offer a yearly plan at two months free.",
                                            create_missing=True), id="remember"),
    pytest.param(lambda s: service.create_niche(s, "area"), id="create_niche"),
])
def test_every_new_project_starts_from_the_default_preset(new_slug, create):
    create(new_slug)
    types = _types(new_slug)
    expected = _expected(presets.REGISTRY["default"])
    assert {s: types[s] for s in expected} == expected
    assert _recorded(new_slug) == {"preset": "default"}


def test_a_gtm_project_starts_with_the_presets_types_and_niches(new_slug):
    service.create_project(new_slug, preset="gtm")
    assert _types(new_slug) == _expected(presets.REGISTRY["gtm"])
    assert _niches(new_slug) == {"gtm", "gtm/reddit", "gtm/linkedin", "gtm/x", "gtm/facebook",
                                 "gtm/hackernews", "gtm/earned-placement", "blog"}
    assert _recorded(new_slug) == {"preset": "gtm"}
    # ... so the GTM skill's writes land without create_missing
    r = service.remember(project=new_slug, niche="gtm/x", type="brand-voice",
                         content="On X we write in first person plural.",
                         metadata={"aspect": "x voice"})
    assert r.status.value == "stored", r.reason


def test_a_preset_applies_only_at_creation(new_slug):
    for bad in ("sales", ""):
        with pytest.raises(InvalidInput, match=f"unknown preset '{bad}'; one of: default, gtm"):
            service.create_project(new_slug, preset=bad)
    with pytest.raises(NotFound):  # a refused preset creates nothing
        service.list_types(new_slug)

    service.create_project(new_slug)
    assert service.create_project(new_slug)["slug"] == new_slug  # still idempotent
    assert service.create_project(new_slug, preset="default")["slug"] == new_slug
    with pytest.raises(InvalidInput, match="already exists with the 'default' preset"):
        service.create_project(new_slug, preset="gtm")
    assert "content-ledger" not in _types(new_slug)


def test_a_type_request_is_validated_even_when_the_type_exists(new_slug):
    service.create_project(new_slug)  # the default preset made 'task' already
    with pytest.raises(InvalidInput, match="a item type surfaces as 'on_query'"):
        service.create_type(new_slug, "task", kind="item", surfacing_policy="always")


def test_the_creator_that_loses_a_race_keeps_the_winners_project(new_slug):
    """A concurrent create of the same project waits for the first and returns its row."""
    out: dict = {}
    with separate_transaction() as first:
        first.execute("INSERT INTO fg_projects (id, slug, metadata) "
                      "VALUES (%s, %s, '{\"preset\": \"gtm\"}')", (str(uuid.uuid4()), new_slug))
        racer = threading.Thread(target=lambda: out.update(row=service.create_project(new_slug)))
        racer.start()
        time.sleep(0.5)  # the racer is now blocked on the uncommitted row
        assert racer.is_alive()
        first.commit()
    racer.join(10)
    assert out["row"]["slug"] == new_slug and out["row"]["metadata"] == {"preset": "gtm"}
    assert _types(new_slug) == {}  # the loser applied nothing on top of the winner


def test_a_preset_that_loses_the_race_to_another_is_refused(new_slug):
    out: dict = {}

    def create():
        try:
            out["row"] = service.create_project(new_slug, preset="gtm")
        except InvalidInput as e:
            out["error"] = str(e)

    with separate_transaction() as first:
        first.execute("INSERT INTO fg_projects (id, slug, metadata) "
                      "VALUES (%s, %s, '{\"preset\": \"default\"}')", (str(uuid.uuid4()), new_slug))
        racer = threading.Thread(target=create)
        racer.start()
        time.sleep(0.5)
        assert racer.is_alive()
        first.commit()
    racer.join(10)
    assert "row" not in out
    assert "already exists with the 'default' preset" in out["error"]


def test_a_preset_this_build_does_not_know_is_named_as_recorded(new_slug):
    service.create_project(new_slug)
    with tx() as cur:  # recorded by a newer build
        cur.execute("UPDATE fg_projects SET metadata = '{\"preset\": \"sales\"}' WHERE slug = %s",
                    (new_slug,))
    assert service.create_project(new_slug)["slug"] == new_slug  # no preset asked: fine
    for asked in ("default", "gtm"):
        with pytest.raises(InvalidInput, match="already exists with the 'sales' preset"):
            service.create_project(new_slug, preset=asked)


# --- the domain reads a preset brings ------------------------------------------------------


def _drift_hint(project: str) -> bool:
    pack = service.context(project)
    return presets.REGISTRY["gtm"].drift_hint in pack.catalog.hints


def _publish(project: str) -> str:
    return post(project, "2026-10-01", "reddit",
                "Zebracorn answers cite brand forums twice as often.").item


def _published(project: str) -> list[str]:
    """What the search the hint names finds of what was published."""
    found = service.search(project, "zebracorn forum citations", include_superseded=True)
    return [e.item for e in found.entries if e.type == "content-ledger"]


def test_a_gtm_project_checks_drift_against_its_published_claims(new_slug):
    service.create_project(new_slug, preset="gtm")
    published = _publish(new_slug)
    assert _drift_hint(new_slug)
    assert _published(new_slug) == [published]


def test_claim_checks_follow_the_types_a_project_holds(new_slug):
    """However a project was created, holding a preset's claim types brings its checks."""
    service.create_project(new_slug)
    service.remember(project=new_slug, niche=None, type="research",
                     content="Zebracorn study: forum citations doubled in AI answers.")
    assert not _drift_hint(new_slug)

    published = _publish(new_slug)
    assert _drift_hint(new_slug)
    assert _published(new_slug) == [published]
    assert _recorded(new_slug) == {"preset": "default"}  # what it was created as is unchanged


def _forget_the_preset(slug: str) -> None:
    with tx() as cur:
        cur.execute("UPDATE fg_projects SET metadata = '{}' WHERE slug = %s", (slug,))


def test_a_project_that_names_no_preset_has_its_claim_checks(new_slug):
    service.create_project(new_slug)
    published = _publish(new_slug)  # it holds the GTM ledger
    _forget_the_preset(new_slug)
    assert _drift_hint(new_slug)
    assert _published(new_slug) == [published]


def test_a_project_that_names_no_preset_and_holds_no_claims_is_default(new_slug):
    service.create_project(new_slug)
    service.remember(project=new_slug, niche=None, type="research",
                     content="Zebracorn study: forum citations doubled in AI answers.")
    _forget_the_preset(new_slug)
    assert not _drift_hint(new_slug)


def test_an_archived_claim_type_keeps_its_claims_but_drops_the_hint(new_slug):
    service.create_project(new_slug)
    published = _publish(new_slug)
    with tx() as cur:  # the ledger type retired: its rows are still what the project published
        cur.execute("UPDATE fg_types SET archived_at = now() WHERE slug = 'content-ledger' "
                    "AND project_id = (SELECT id FROM fg_projects WHERE slug = %s)", (new_slug,))
    assert not _drift_hint(new_slug)  # no live claim type, nothing to check before writing
    named = service.search(new_slug, "zebracorn forum citations", type="content-ledger")
    assert [e.item for e in named.entries] == [published]


def test_a_type_created_by_a_write_takes_its_preset_definition(new_slug):
    """The GTM project has no backlog types; an agent saving an idea there must get a
    backlog item (status, scores, listed and ranked), not a plain note."""
    service.create_project(new_slug, preset="gtm")
    r = service.remember(project=new_slug, niche=None, type="idea", create_missing=True,
                         content="Offer agencies a yearly plan at two months free.",
                         fields={"impact": 4, "effort": 2, "confidence": 3})
    assert r.status.value == "stored", r.reason
    assert _types(new_slug)["idea"] == _expected(presets.REGISTRY["default"])["idea"]
    assert [e.item for e in service.list_items(new_slug, kind="item").entries] == [r.item]
    assert service.rank(new_slug).entries[0].roi == 6
    # a name no preset defines is still a plain note type
    service.remember(project=new_slug, niche=None, type="hunches", create_missing=True,
                     content="Agencies may prefer quarterly billing over yearly.")
    assert _types(new_slug)["hunches"]["kind"] == "note"


def test_what_is_saved_as_a_rule_is_in_force_like_any_other(new_slug):
    """An app that has not read the types of a project says "rule". Filed as a note, it would
    never reach anybody as one."""
    service.create_project(new_slug)
    said = dict(project=new_slug, niche=None, type="rule", origin="user",
                content="Contracts are signed on paper.")
    with pytest.raises(NotFound, match="a rule is saved here as 'decision' or 'preference'"):
        service.remember(**said)
    saved = service.remember(**said, create_missing=True)
    assert _types(new_slug)["rule"]["kind"] == "rule"
    assert [r.item for r in service.context(new_slug).pinned] == [saved.item]


def test_a_type_named_after_a_kind_is_of_that_kind(new_slug):
    service.create_project(new_slug)
    for word in ("record", "item", "note"):
        service.remember(project=new_slug, niche=None, type=word, create_missing=True,
                         content=f"The first {word} of the shop.")
    assert {w: _types(new_slug)[w]["kind"] for w in ("record", "item", "note")} == {
        "record": "record", "item": "item", "note": "note"}



def test_a_post_is_one_entry_in_any_project_however_often_it_is_saved(new_slug):
    """A repost of the same claim on a new date is its own entry, a replay is one."""
    service.create_project(new_slug)  # default preset: no ledger type yet
    entry = dict(project=new_slug, niche="gtm/reddit", type="content-ledger", create_missing=True)
    claim = "Brands cited by AI get 3x the clicks"
    first = service.remember(**entry, content=f"2026-10-01 reddit claim={claim}",
                             metadata={"date": "2026-10-01", "platform": "reddit", "claim": claim})
    again = service.remember(**entry, content=f"2026-10-01 reddit claim={claim}",
                             metadata={"date": "2026-10-01", "platform": "reddit", "claim": claim})
    later = service.remember(**entry, content=f"2026-10-08 reddit claim={claim}",
                             metadata={"date": "2026-10-08", "platform": "reddit", "claim": claim})
    assert (first.status.value, again.status.value, later.status.value) == (
        "stored", "deduped", "stored")
    assert _types(new_slug)["content-ledger"] == _expected(presets.REGISTRY["gtm"])["content-ledger"]
    # two posts with no claim on one day are two entries, not one replacing the other
    a = service.remember(**entry, content="2026-10-02 reddit lever=comment topic=pricing thread",
                         metadata={"date": "2026-10-02", "platform": "reddit"})
    b = service.remember(**entry, content="2026-10-02 reddit lever=post topic=launch week recap",
                         metadata={"date": "2026-10-02", "platform": "reddit"})
    assert (a.status.value, b.status.value) == ("stored", "stored") and a.item != b.item


def test_a_claim_with_a_new_figure_is_kept_and_points_at_the_old_one(new_slug):
    service.create_project(new_slug, preset="gtm")
    old = service.remember(project=new_slug, niche="gtm/reddit", type="claims",
                           content="38% of AI citations in the November sample came from 3 domains.")
    new = service.remember(project=new_slug, niche="gtm/reddit", type="claims",
                           content="41% of AI citations in the November sample came from 3 domains.")
    assert new.status.value == "stored" and new.item != old.item
    assert [s.item for s in new.similar] == [old.item]
