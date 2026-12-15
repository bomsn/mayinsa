"""Compaction worker (v1: minimal). Moves long-superseded rows to the cold 'archive'
tier so the active surface stays small while history lives forever (never deleted).

Deferred/expandable: roll-up of old digest entries into summaries, salience decay.
The v1 core already keeps the active surface clean via supersession + soft-forget;
this just ages superseded history out of the active tier.
"""

from __future__ import annotations

from ..store import get_store


def run_once(archive_after_days: int = 30) -> int:
    """Archive rows superseded/forgotten longer than the window. Returns rows moved."""
    with get_store().write() as tx:
        return tx.archive_expired(archive_after_days)


def run_forever(interval_seconds: float = 86400.0, archive_after_days: int = 30) -> None:
    """Run compaction on a fixed cadence (default daily). Deployed as a small service
    or a cron; the entrypoint exposes a `compactor` command for this."""
    import logging
    import time

    from ..config import get_settings
    from ..logging_cfg import configure_logging

    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    log = logging.getLogger(__name__)
    while True:
        try:
            moved = run_once(archive_after_days)
            log.info("compactor archived %d superseded rows", moved)
            time.sleep(interval_seconds)
        except Exception:
            log.exception("compactor pass failed; retrying in 60s")
            time.sleep(min(60.0, interval_seconds))


if __name__ == "__main__":
    import os

    if os.environ.get("COMPACTOR_LOOP", "").lower() in ("1", "true", "on"):
        run_forever()
    else:
        print({"archived": run_once()})
