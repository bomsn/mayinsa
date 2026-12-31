"""A project's areas, for both stores.

An area is one row with its path, the area above it and the paths it had before: a
renamed area is found under its old names by apps that still use them (``core/areas.py``
decides how).
"""

from __future__ import annotations

from .base import Row
from .spelling import Spelling
from .sql import LIVE_IN_NICHE, child_of


class AreaReads(Spelling):
    _by_path = "n.slug"  # Postgres spells byte order out

    def niche(self, project_id: str, path: str) -> Row | None:
        return self.ask_one("SELECT * FROM fg_niches WHERE project_id = :p AND slug = :s",
                            {"p": project_id, "s": path})

    def niche_slugs(self, project_id: str) -> list[str]:
        rows = self.ask("SELECT slug FROM fg_niches WHERE project_id = :p "
                        "AND archived_at IS NULL", {"p": project_id})
        return [r["slug"] for r in rows]

    def niche_ids(self, project_id: str, paths: list[str]) -> list[str]:
        rows = self.ask("SELECT id FROM fg_niches WHERE project_id = :p "
                        f"AND {self.among('slug', 'paths')}", {"p": project_id, "paths": paths})
        return [str(r["id"]) for r in rows]

    def niche_path(self, niche_id: str) -> str | None:
        row = self.ask_one("SELECT slug FROM fg_niches WHERE id = :id", {"id": niche_id})
        return row["slug"] if row else None

    def renamed_niches(self, project_id: str) -> list[Row]:
        """Every area that had another path before, with its paths."""
        return self.ask(
            "SELECT n.id, n.slug, n.old_paths FROM fg_niches n WHERE n.project_id = :p "
            f"AND n.old_paths <> '[]' ORDER BY {self._by_path}", {"p": project_id})

    def niche_children(self, project_id: str, parent: str | None, limit: int) -> list[Row]:
        """The areas directly under the one at path ``parent``, or the top ones; a path no
        area has matches nothing."""
        return self.ask(f"""
            SELECT n.slug, count(m.id) AS memories
            FROM fg_niches n LEFT JOIN {LIVE_IN_NICHE}
            WHERE n.project_id = :p AND n.archived_at IS NULL
                AND {child_of(parent, ':p', ':parent')}
            GROUP BY n.id ORDER BY memories DESC, {self._by_path} LIMIT :limit""",
            {"p": project_id, "parent": parent, "limit": limit})

    def niches_with_counts(self, project_id: str) -> list[Row]:
        return self.ask(f"""
            SELECT n.slug, n.title, n.description, count(m.id) AS memories
            FROM fg_niches n LEFT JOIN {LIVE_IN_NICHE}
            WHERE n.project_id = :p AND n.archived_at IS NULL
            GROUP BY n.id ORDER BY {self._by_path}""", {"p": project_id})

    def niche_subtree(self, project_id: str, path: str) -> list[Row]:
        """The area at ``path`` and every one below it, each after the one above it."""
        return self.ask(f"""
            WITH RECURSIVE sub AS (
                SELECT id, slug, old_paths FROM fg_niches WHERE project_id = :p AND slug = :path
                UNION ALL
                SELECT c.id, c.slug, c.old_paths FROM fg_niches c JOIN sub ON c.parent_id = sub.id
            ) SELECT n.id, n.slug, n.old_paths FROM sub n ORDER BY {self._by_path}""",
            {"p": project_id, "path": path})

    def niche_subtree_ids(self, project_id: str, path: str) -> list[str]:
        return [str(r["id"]) for r in self.niche_subtree(project_id, path)]


class AreaWrites(AreaReads):
    def hold_niches(self, project_id: str, *, to_move: bool = False) -> None:
        """Until this ends no area of the project is moved, and with ``to_move`` none is made."""
        self.ask_one("SELECT t.id FROM fg_projects t WHERE t.id = :p"
                     f"{self.to_change if to_move else self.to_refer}", {"p": project_id})

    def title_niche(self, niche_id: str, title: str) -> None:
        self.tell("UPDATE fg_niches SET title = :title, updated_at = :now WHERE id = :id",
                  {"id": niche_id, "title": title, "now": self.now()})

    def place_niche(self, niche_id: str, path: str, parent_id: str | None) -> None:
        self.tell("UPDATE fg_niches SET slug = :path, parent_id = :up, updated_at = :now "
                  "WHERE id = :id",
                  {"id": niche_id, "path": path, "up": parent_id, "now": self.now()})

    def set_old_paths(self, niche_id: str, paths: list[str]) -> None:
        self.tell("UPDATE fg_niches SET old_paths = :paths WHERE id = :id",
                  {"id": niche_id, "paths": self.as_json(paths)})
