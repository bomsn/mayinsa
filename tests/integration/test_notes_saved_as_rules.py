"""The data step that turns what was saved as a "rule", and kept as a note, into a rule."""

from __future__ import annotations

import json
import uuid

import pytest

from mayinsa import post_deploy
from mayinsa.core import service, transfer
from mayinsa.migrations.post_deploy import m2026_12_31_notes_saved_as_rules as step
from tests.sql import fetch_all, tx


@pytest.fixture()
def shop(db):
    """A project as the release before left it: "rule" is a note type a save made."""
    slug = f"test-{uuid.uuid4().hex[:10]}"
    service.create_project(slug)
    service.create_type(slug, "rule", kind="note")
    service.create_type(slug, "hunches", kind="note")
    _set_ledger(applied=False)
    yield slug
    with tx() as cur:
        cur.execute("DELETE FROM fg_projects WHERE slug = %s", (slug,))
    _set_ledger(applied=True)


def _set_ledger(*, applied: bool) -> None:
    with tx() as cur:
        cur.execute("DELETE FROM fg_deploy_migrations WHERE id = %s", (step.ID,))
        if applied:
            cur.execute("INSERT INTO fg_deploy_migrations (id, status, applied_at) "
                        "VALUES (%s, 'applied', now())", (step.ID,))


def _save(slug: str, content: str, *, type: str = "rule", origin: str = "user") -> str:
    saved = service.remember(project=slug, niche=None, type=type, content=content, origin=origin)
    assert saved.status.value == "stored", saved.reason
    return saved.item


def _settle() -> dict:
    report = post_deploy.run()
    assert report["ok"], report
    return next(r for r in report["results"] if r["id"] == step.ID)


def _in_force(slug: str) -> list[str]:
    return [r.item for r in service.context(slug).pinned]


def _statuses(slug: str) -> dict[str, set[str | None]]:
    rows = fetch_all("SELECT m.item_no, m.status FROM fg_memories m JOIN fg_projects p "
                     "ON p.id = m.project_id WHERE p.slug = %s", (slug,))
    return {f"#{n}": {r["status"] for r in rows if r["item_no"] == n} for n in {r["item_no"] for r in rows}}


def test_what_a_person_asked_for_is_in_force_and_what_an_app_thought_of_waits(shop):
    said = _save(shop, "Contracts are signed on paper.")
    service.update(said, project=shop, content="Contracts are signed on paper, in blue ink.", origin="user")
    thought = _save(shop, "Offer tea to people who wait.", origin="agent")
    other = _save(shop, "Mondays may be quiet.", type="hunches")
    assert _in_force(shop) == []
    done = _settle()
    assert (done["status"], done["detail"]) == ("applied", "1 type(s) with 3 version(s) became rules")
    assert _in_force(shop) == [said]
    # the version before the change says the same of itself as in any rule's history
    assert _statuses(shop) == {said: {"active"}, thought: {"proposed"}, other: {None}}
    # and it goes on as a rule: changed, retired, added to
    assert service.update(said, project=shop, status="retired", origin="user").status.value == "updated"
    added = _save(shop, "Visitors sign in at the desk.")
    assert _in_force(shop) == [added]
    assert _settle()["status"] == "already applied"


def test_a_note_type_somebody_described_stays_one(shop):
    with tx() as cur:
        cur.execute("UPDATE fg_types SET description = 'Rules of the games we sell.' WHERE slug = 'rule' "
                    "AND project_id = (SELECT id FROM fg_projects WHERE slug = %s)", (shop,))
    noted = _save(shop, "In chess, white begins.")
    assert _settle()["detail"] == "0 type(s) with 0 version(s) became rules"
    assert _in_force(shop) == [] and _statuses(shop) == {noted: {None}}


def test_a_file_from_before_is_repaired_on_its_way_in(shop):
    said = _save(shop, "Contracts are signed on paper.")
    thought = _save(shop, "Offer tea to people who wait.", origin="agent")
    lines = transfer.export([shop]).lines
    assert step.ID not in json.loads(lines[0])["data_steps"]
    transfer.import_(iter(lines), actor="local", replace=True)
    assert _in_force(shop) == [said]
    assert _statuses(shop) == {said: {"active"}, thought: {"proposed"}}
