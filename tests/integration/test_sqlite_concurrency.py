"""Several OS processes writing one SQLite file at once, contending for the same rows.

The file has one write lock; each write takes it before it reads what it decides on, so
writers queue instead of racing. Four processes keep restating one keyed rule (each a
new version of the same item), flip one shared item's status, add their own items and
list in between. Afterwards: no write failed or was lost, every item has exactly one
live version, and item numbers are unique.
"""

from __future__ import annotations

import multiprocessing as mp

import pytest

from mayinsa.core import service
from tests.sql import fetch_all, fetch_one

pytestmark = pytest.mark.sqlite_only

_WORKERS, _ROUNDS = 4, 15


def test_processes_writing_the_same_items_queue_and_lose_nothing(project):
    service.create_type(project, "idea", kind="item")
    service.create_type(project, "rule", kind="rule", subject_keys=["topic"])
    shared = service.remember(project=project, niche=None, type="idea",
                              content="The shared backlog item every worker parks and reopens.")
    assert shared.item == "#1"

    ctx = mp.get_context("spawn")
    out = ctx.Queue()
    from tests.integration._sqlite_worker import contend

    procs = [ctx.Process(target=contend, args=(project, w, _ROUNDS, out))
             for w in range(_WORKERS)]
    for p in procs:
        p.start()
    results = [out.get(timeout=300) for _ in procs]
    for p in procs:
        p.join(timeout=60)
    errors = [e for errs, _ in results for e in errs]
    assert errors == []

    pid = "(SELECT id FROM fg_projects WHERE slug = %s)"
    # every item has one live version, and numbers are unique
    assert fetch_all(f"SELECT item_no, count(*) AS n FROM fg_memories WHERE project_id = {pid} "
                     "AND expired_at IS NULL GROUP BY item_no HAVING count(*) > 1",
                     (project,)) == []
    ideas = fetch_one(f"SELECT count(*) AS n FROM fg_memories m JOIN fg_types t "
                      f"ON t.id = m.type_id WHERE m.project_id = {pid} AND t.slug = 'idea' "
                      "AND m.expired_at IS NULL", (project,))["n"]
    assert ideas == 1 + _WORKERS * _ROUNDS
    # the keyed rule: one item, one live version, and every restatement became a version
    rule_rows = fetch_all(f"SELECT m.item_no, m.expired_at FROM fg_memories m JOIN fg_types t "
                          f"ON t.id = m.type_id WHERE m.project_id = {pid} AND t.slug = 'rule'",
                          (project,))
    assert len({r["item_no"] for r in rule_rows}) == 1
    assert sum(r["expired_at"] is None for r in rule_rows) == 1
    assert len(rule_rows) == sum(updates for _, updates in results) == _WORKERS * _ROUNDS
    # the shared item went through every status change as a version, none lost
    versions = fetch_one(f"SELECT count(*) AS n FROM fg_memories WHERE project_id = {pid} "
                         "AND item_no = 1", (project,))["n"]
    assert versions >= 2 and fetch_one(
        f"SELECT count(*) AS n FROM fg_memories WHERE project_id = {pid} AND item_no = 1 "
        "AND expired_at IS NULL", (project,))["n"] == 1
