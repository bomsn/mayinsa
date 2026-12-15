"""The compactor moves long-expired versions to the archive tier, on either store: what
is live never moves, a version expired recently stays where it is, and an archived
version is still history."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from mayinsa.core import service
from mayinsa.workers import compactor
from tests.sql import fetch_all, tx


def _versions(project: str, item: str) -> list[dict]:
    return fetch_all("SELECT m.id::text AS id, m.content, m.tier, m.expired_at FROM fg_memories m "
                     "JOIN fg_projects p ON p.id = m.project_id WHERE p.slug = %s "
                     "AND m.item_no = %s ORDER BY m.recorded_at, m.id", (project, int(item[1:])))


def test_long_expired_versions_move_to_the_archive_and_stay_history(project):
    service.create_type(project, "note", kind="note")
    r = service.remember(project=project, niche=None, type="note",
                         content="The tapirpoint pricing test ran in March.")
    service.update(r.item, project=project, content="The tapirpoint pricing test ran in April.")
    service.update(r.item, project=project, content="The tapirpoint pricing test ran in May.")
    first, second, live = _versions(project, r.item)
    now = datetime.now(UTC)
    with tx() as cur:  # expired 40 and 10 days ago
        cur.execute("UPDATE fg_memories SET expired_at = %s WHERE id = %s",
                    (now - timedelta(days=40), first["id"]))
        cur.execute("UPDATE fg_memories SET expired_at = %s WHERE id = %s",
                    (now - timedelta(days=10), second["id"]))

    assert compactor.run_once(archive_after_days=30) >= 1
    tiers = {v["content"]: v["tier"] for v in _versions(project, r.item)}
    assert tiers == {first["content"]: "archive", second["content"]: "active",
                     live["content"]: "active"}
    assert compactor.run_once(archive_after_days=30) == 0  # nothing moves twice
    found = service.search(project, "tapirpoint March", include_superseded=True)
    assert r.item in [e.item for e in found.entries]
