"""How much is in use is counted the same way on both stores."""

from __future__ import annotations

from mayinsa.core import service
from mayinsa.store import get_store


def _used() -> tuple[int, int]:
    with get_store().read() as tx:
        return tx.count_live_memories(), tx.count_text_bytes()


def test_only_what_is_there_now_counts_and_in_bytes(db):
    before = _used()
    service.create_project("room-one")
    saved = service.remember(project="room-one", niche=None, type="decision", content="caf" + chr(0xE9),
                             body="why")
    assert _used() == (before[0] + 1, before[1] + 8)
    service.update(saved.id, project="room-one", content="tea")
    assert _used() == (before[0] + 1, before[1] + 6)
    service.forget(saved.item, project="room-one")
    assert _used() == before
