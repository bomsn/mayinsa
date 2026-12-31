"""The areas an import puts back, each under the one its path names."""

from __future__ import annotations

from ..store import Row, WriteTx
from .slugs import ancestor_paths


def restore_niches(tx: WriteTx, project_id: str, rows: list[Row]) -> None:
    """Each area under the one its path names. A path sorts after the path above it, and
    a hand-edited file that leaves one out gets it."""
    ids: dict[str, str] = {}
    by_path = {r["slug"]: r for r in rows}
    for path in sorted({p for slug in by_path for p in (*ancestor_paths(slug), slug)}):
        above = path.rpartition("/")[0]
        parent_id = ids[above] if above else None
        if path in by_path:
            row = by_path[path]
            tx.restore_niche({**row, "project_id": project_id, "parent_id": parent_id})
        else:
            row = tx.ensure_niche(project_id, path, parent_id)
        ids[path] = row["id"]
