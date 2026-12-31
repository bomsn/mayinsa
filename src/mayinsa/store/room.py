"""How much is in use, for both stores."""

from __future__ import annotations

from ..core.kinds import FINISHED_STATUSES
from .spelling import Spelling

_LIVE = ("FROM fg_memories m JOIN fg_projects p ON p.id = m.project_id "
         "WHERE m.expired_at IS NULL AND p.archived_at IS NULL")


# What waits for its person's yes, or is over, takes no place of its own. Its words still count.
_USES_NONE = ", ".join(f"'{status}'" for status in ("proposed", *FINISHED_STATUSES))


class RoomReads(Spelling):
    # Bytes, as Postgres knows them without unpacking a long text: every save asks.
    text_size = "octet_length({})"

    def count_live_memories(self) -> int:
        return int(self._one(f"SELECT count(*) AS n {_LIVE}")["n"])

    def count_memories_in_use(self) -> int:
        return int(self._one(f"SELECT count(*) AS n {_LIVE} "
                             f"AND coalesce(m.status, '') NOT IN ({_USES_NONE})")["n"])

    def count_text_bytes(self) -> int:
        content, body = self.text_size.format("m.content"), self.text_size.format("m.body")
        return int(self._one(f"SELECT coalesce(sum({content} + coalesce({body}, 0)), 0) "
                             f"AS n {_LIVE}")["n"])


class SqliteRoom(RoomReads):
    text_size = "length(CAST({} AS BLOB))"
