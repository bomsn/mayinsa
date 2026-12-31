"""Every item has one stable number in its project, and Postgres hands them out: a version goes
on with the number of the one it replaces, whoever writes at the same moment."""

from __future__ import annotations

import threading

import pytest
from psycopg import errors as pg_errors

from mayinsa.core import service
from mayinsa.db import fetch_all, fetch_one, tx
from tests.scenarios.generators import ideas

pytestmark = pytest.mark.postgres_only  # its trigger and its index


def test_versions_share_a_number_and_new_items_count_up(project):
    service.create_type(project, "voice", surfacing_policy="always", merge_mode="canonical",
                        subject_keys=["aspect"])
    first = service.remember(project=project, niche=None, type="voice", content="Tone is calm.",
                             metadata={"aspect": "tone"})
    revised = service.remember(project=project, niche=None, type="voice", content="Tone is warm.",
                               metadata={"aspect": "tone"})
    edited = service.update(revised.id, content="Tone is warm and direct.")
    other = service.remember(project=project, niche=None, type="voice", content="Pace is brisk.",
                             metadata={"aspect": "pace"})
    rows = {r["id"]: r for r in fetch_all(
        "SELECT id::text AS id, item_no, status, origin FROM fg_memories "
        "WHERE id = ANY(%s::uuid[])", ([first.id, revised.id, edited.id, other.id],))}
    assert rows[first.id]["item_no"] == rows[revised.id]["item_no"] == rows[edited.id]["item_no"]
    assert rows[other.id]["item_no"] == rows[first.id]["item_no"] + 1
    assert {r["status"] for r in rows.values()} == {"active"}  # rules default to in force
    nxt = fetch_one("SELECT next_item_no FROM fg_projects WHERE slug = %s", (project,))["next_item_no"]
    assert nxt == rows[other.id]["item_no"] + 1


def test_types_written_without_a_kind_get_one(project):
    expected = {"always": "rule", "digest": "record", "on_query": "note", "reference": "pointer"}
    for policy, kind in expected.items():
        slug = f"t-{policy.replace('_', '-')}"
        service.create_type(project, slug, surfacing_policy=policy, merge_mode="log")
        got = fetch_one("SELECT t.kind FROM fg_types t JOIN fg_projects p ON p.id = t.project_id "
                        "WHERE p.slug = %s AND t.slug = %s", (project, slug))["kind"]
        assert got == kind


def test_two_live_rows_can_never_share_a_number(project):
    service.create_type(project, "notes", surfacing_policy="on_query", merge_mode="log")
    a = service.remember(project=project, niche=None, type="notes", content="First live entry.")
    b = service.remember(project=project, niche=None, type="notes", content="Second live entry here.")
    taken = fetch_one("SELECT item_no FROM fg_memories WHERE id = %s", (a.id,))["item_no"]
    with pytest.raises(pg_errors.UniqueViolation), tx() as cur:
        cur.execute("UPDATE fg_memories SET item_no = %s WHERE id = %s", (taken, b.id))


def test_concurrent_new_items_get_distinct_consecutive_numbers(project):
    service.create_type(project, "notes", surfacing_policy="on_query", merge_mode="log")
    # distinct ideas (pairwise similarity <= 0.59), so none near-dup-merges into another
    texts = [i.text for i in ideas(12, seed=11)]
    errors: list[str] = []

    def write(text: str) -> None:
        try:
            service.remember(project=project, niche=None, type="notes", content=text)
        except Exception as e:  # noqa: BLE001
            errors.append(repr(e))

    threads = [threading.Thread(target=write, args=(t,)) for t in texts]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []
    nums = sorted(r["item_no"] for r in fetch_all(
        "SELECT m.item_no FROM fg_memories m JOIN fg_projects p ON p.id = m.project_id "
        "WHERE p.slug = %s", (project,)))
    assert nums == list(range(1, len(texts) + 1))
