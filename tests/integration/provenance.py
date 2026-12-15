"""Expected provenance tags, read from the database itself (not through the renderer), so
a test asserting a whole line pins the date the version really carries."""

from __future__ import annotations

from datetime import UTC

from tests.sql import fetch_one


def saved_on(memory_id: str) -> str:
    """The UTC date a version was saved, as tags print it (YYYY-MM-DD)."""
    row = fetch_one("SELECT recorded_at FROM fg_memories WHERE id = %s", (memory_id,))
    assert row, memory_id
    return row["recorded_at"].astimezone(UTC).strftime("%Y-%m-%d")


def live_id(project: str, item_no: int) -> str:
    """The live version of an item, for tests that only know its number."""
    row = fetch_one("SELECT m.id::text AS id FROM fg_memories m JOIN fg_projects p "
                    "ON p.id = m.project_id WHERE p.slug = %s AND m.item_no = %s "
                    "AND m.expired_at IS NULL", (project, item_no))
    assert row, (project, item_no)
    return row["id"]
