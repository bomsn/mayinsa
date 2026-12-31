"""What it is time to look at again: whether it still holds. For both stores."""

from __future__ import annotations

from .base import Row
from .spelling import Spelling
from .sql import PROVENANCE


class CheckReads(Spelling):
    def due_checks(self, today: str, not_statuses: list[str], limit: int,
                   project: str | None = None) -> list[Row]:
        """The live memories whose day has come, in this project or every one in use, longest
        due first; ``total`` on each says how many there are in all."""
        here = "AND p.slug = :project" if project else ""
        return self.ask(f"""
            SELECT m.id, m.item_no, m.content, m.body, m.status, m.check_on, {PROVENANCE},
                   (SELECT min(v.recorded_at) FROM fg_memories v WHERE v.project_id = m.project_id
                       AND v.item_no = m.item_no AND v.check_on = m.check_on) AS chosen_at,
                   t.kind, n.slug AS niche, p.slug AS project,
                   coalesce(p.title, p.slug) AS project_title, count(*) OVER () AS total
            FROM fg_projects p JOIN fg_memories m ON m.project_id = p.id
            JOIN fg_types t ON t.id = m.type_id LEFT JOIN fg_niches n ON n.id = m.niche_id
            WHERE p.archived_at IS NULL AND m.expired_at IS NULL AND m.check_on <= :today
                AND NOT ({self.among("coalesce(m.status, '')", "over")}) {here}
            ORDER BY m.check_on, m.recorded_at, m.id LIMIT :n""",
            {"today": today, "n": limit, "over": not_statuses, "project": project})
