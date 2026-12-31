"""The keys that tell rules apart, for both stores."""

from __future__ import annotations

from .base import Row
from .spelling import Spelling


class RuleReads(Spelling):
    def key_holders(self, type_id: str, subject: str) -> list[Row]:
        """The live items with this key, each with its area's path (None: the project's own)."""
        return self.ask(
            "SELECT m.id, m.item_no, m.niche_id, n.slug AS niche FROM fg_memories m "
            "LEFT JOIN fg_niches n ON n.id = m.niche_id WHERE m.type_id = :type "
            "AND m.subject = :subject AND m.expired_at IS NULL ORDER BY m.item_no, m.id",
            {"type": type_id, "subject": subject})
