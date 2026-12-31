"""Batched context() digest query parity (Postgres & SQLite) and constant query count."""

from __future__ import annotations

from mayinsa.core import service
from mayinsa.store import get_store
from mayinsa.store.postgres import PgRead
from mayinsa.store.sqlite import SqliteRead
from tests.sql import tx as own_sql


def test_digests_hold_the_latest_of_every_type_in_one_question(db, project, monkeypatch):
    """Each type's newest entries in scope, in order, with the count of all of them; and
    context() asks once, however many such types a project has."""
    service.create_project(project)
    service.create_niche(project, "backend")
    service.create_niche(project, "frontend")

    types_spec = [
        ("release-log", 2),
        ("incident-log", 3),
        ("metric-log", 1),
        ("empty-log", 4),
    ]
    for slug, n in types_spec:
        service.create_type(project, slug, kind="record", surfacing_policy="digest",
                            merge_mode="log", digest_n=n)

    for i in range(5):
        service.remember(project=project, niche=None, type="release-log",
                         content=f"Release v1.{i} rolled out cleanly.")
        service.remember(project=project, niche="backend", type="incident-log",
                         content=f"Backend incident #{i} mitigated via circuit breaker.")
        service.remember(project=project, niche="frontend", type="incident-log",
                         content=f"Frontend incident #{i} unrelated scope.")
        service.remember(project=project, niche=None, type="metric-log",
                         content=f"Metric snapshot #{i} recorded.")

    with get_store().read() as tx:
        proj = tx.project(project)
        assert proj is not None
        niche_ids = tx.niche_ids(proj["id"], ["backend"])
        dts = [dt for dt in tx.digest_types(proj["id"], None) if dt["slug"] in dict(types_spec)]
        type_limits = [(dt["id"], dt["digest_n"]) for dt in dts]

        batched = tx.digests(proj["id"], type_limits, niche_ids)
    assert len(type_limits) == len(types_spec)
    for tid, lim in type_limits:
        with own_sql() as cur:
            cur.execute("SELECT id::text AS id, item_no, content FROM fg_memories "
                        "WHERE type_id = %s AND expired_at IS NULL "
                        "AND (niche_id IS NULL OR niche_id = ANY(%s)) "
                        "ORDER BY recorded_at DESC, id", (tid, niche_ids))
            every = [dict(row) for row in cur.fetchall()]
        rows, total = batched.get(tid, ([], 0))
        assert total == len(every)
        assert [{k: row[k] for k in ("id", "item_no", "content")} for row in rows] == every[:lim]

    asked = 0
    for cls in (PgRead, SqliteRead):
        def counted(self, *a, _real=cls.digests, **k):
            nonlocal asked
            asked += 1
            return _real(self, *a, **k)

        monkeypatch.setattr(cls, "digests", counted)
    pack = service.context(project, niche="backend")
    assert asked == 1
    digest_map = {d.type: d for d in pack.digests}
    assert digest_map["release-log"].n == 2 and digest_map["release-log"].total == 5
    assert digest_map["incident-log"].n == 3 and digest_map["incident-log"].total == 5
    assert digest_map["metric-log"].n == 1 and digest_map["metric-log"].total == 5
    assert "empty-log" not in digest_map

    # Verify tx.digests(empty, ...) returns empty dict safely.
    with get_store().read() as tx:
        assert tx.digests(proj["id"], [], []) == {}
