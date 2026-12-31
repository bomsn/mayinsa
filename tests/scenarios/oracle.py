"""Ground-truth reads and time travel, by direct SQL. Used for assertions and setup only.

The adapter is what an agent can do; the oracle is what is actually stored. Keeping
them apart means a scenario can't pass because the product graded itself.
"""

from __future__ import annotations

from datetime import timedelta

from tests.sql import fetch_all, fetch_one, tx


def live_rows(project: str, type: str | None = None) -> list[dict]:
    """Every live (not superseded/forgotten) row in the project, oldest first."""
    sql = ("SELECT m.id::text AS id, m.content, m.subject, t.slug AS type, n.slug AS niche "
           "FROM fg_memories m JOIN fg_projects p ON p.id = m.project_id "
           "JOIN fg_types t ON t.id = m.type_id LEFT JOIN fg_niches n ON n.id = m.niche_id "
           "WHERE p.slug = %s AND m.expired_at IS NULL")
    params: list = [project]
    if type:
        sql += " AND t.slug = %s"
        params.append(type)
    return fetch_all(sql + " ORDER BY m.recorded_at, m.id", tuple(params))


def live_count(project: str, type: str | None = None) -> int:
    return len(live_rows(project, type))


def row(memory_id: str) -> dict | None:
    return fetch_one("SELECT *, id::text AS id FROM fg_memories WHERE id = %s", (memory_id,))


def first_id(project: str, item: str) -> str:
    """The id an item's first version was given, whatever became of it since."""
    return fetch_one("SELECT m.id::text AS id FROM fg_memories m JOIN fg_projects p "
                     "ON p.id = m.project_id WHERE p.slug = %s AND m.item_no = %s "
                     "ORDER BY m.recorded_at, m.id LIMIT 1", (project, int(item[1:])))["id"]


_TIME_COLUMNS = ("created_at", "updated_at", "recorded_at", "valid_from",
                 "last_touched_at", "last_surfaced_at")


def backdate(project: str, days: int, *, contents: list[str] | None = None) -> None:
    """Move rows' timestamps ``days`` into the past, as if written then.

    Shifts every timestamp column, so a staleness rule reads whichever column it was
    built on. ``contents`` limits it to rows whose content starts with one of the given
    strings. The shift is computed here, so it means the same on either store.
    """
    cols = ", ".join(_TIME_COLUMNS)
    shift = timedelta(days=days)
    with tx() as cur:
        cur.execute(f"SELECT id::text AS id, content, {cols} FROM fg_memories "
                    "WHERE project_id = (SELECT id FROM fg_projects WHERE slug = %s)",
                    (project,))
        for r in cur.fetchall():
            if contents and not r["content"].startswith(tuple(contents)):
                continue
            moved = [r[c] - shift if r[c] is not None else None for c in _TIME_COLUMNS]
            cur.execute("UPDATE fg_memories SET "
                        + ", ".join(f"{c} = %s" for c in _TIME_COLUMNS) + " WHERE id = %s",
                        (*moved, r["id"]))


def live_items(project: str, type: str | None = None) -> set[str]:
    """The live items' references (#n), as the product numbers them."""
    sql = ("SELECT m.item_no FROM fg_memories m JOIN fg_projects p ON p.id = m.project_id "
           "JOIN fg_types t ON t.id = m.type_id WHERE p.slug = %s AND m.expired_at IS NULL")
    params: list = [project]
    if type:
        sql += " AND t.slug = %s"
        params.append(type)
    return {f"#{r['item_no']}" for r in fetch_all(sql, tuple(params))}


def live_status(project: str, content: str) -> str | None:
    r = fetch_one("SELECT m.status FROM fg_memories m JOIN fg_projects p ON p.id = m.project_id "
                  "WHERE p.slug = %s AND m.content = %s AND m.expired_at IS NULL",
                  (project, content))
    return r["status"] if r else None
