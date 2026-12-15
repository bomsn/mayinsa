"""Batched context() digest query parity (Postgres & SQLite) and constant query count."""

from __future__ import annotations

from mayinsa.core import service
from mayinsa.store import get_store
from mayinsa.store.postgres import PgRead
from mayinsa.store.sqlite import SqliteRead


def test_batched_digests_matches_per_type_digest_on_both_stores(db, project, monkeypatch):
    """tx.digests() must return exact identical items, ordering, and totals as per-type tx.digest(),
    and context() must call tx.digests() in one round trip regardless of digest type count."""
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

        batched = tx.digests(type_limits, niche_ids)
        for tid, lim in type_limits:
            single_rows, single_total = tx.digest(tid, niche_ids, lim)
            batch_rows, batch_total = batched.get(tid, ([], 0))
            assert batch_total == single_total
            assert [r["id"] for r in batch_rows] == [r["id"] for r in single_rows]
            assert batch_rows == single_rows

    # context() uses tx.digests() once and never loops tx.digest() per type.
    calls = {"digest": 0, "digests": 0}
    for cls in (PgRead, SqliteRead):
        orig_d = cls.digest
        orig_ds = cls.digests

        def _wrap_d(self, *a, _orig=orig_d, **k):
            calls["digest"] += 1
            return _orig(self, *a, **k)

        def _wrap_ds(self, *a, _orig=orig_ds, **k):
            calls["digests"] += 1
            return _orig(self, *a, **k)

        monkeypatch.setattr(cls, "digest", _wrap_d)
        monkeypatch.setattr(cls, "digests", _wrap_ds)
    pack = service.context(project, niche="backend")
    assert calls == {"digest": 0, "digests": 1}
    digest_map = {d.type: d for d in pack.digests}
    assert digest_map["release-log"].n == 2 and digest_map["release-log"].total == 5
    assert digest_map["incident-log"].n == 3 and digest_map["incident-log"].total == 5
    assert digest_map["metric-log"].n == 1 and digest_map["metric-log"].total == 5
    assert "empty-log" not in digest_map

    # Verify tx.digests(empty, ...) returns empty dict safely.
    with get_store().read() as tx:
        assert tx.digests([], []) == {}
