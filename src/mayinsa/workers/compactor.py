"""The daily pass. Moves long-superseded rows to the cold 'archive'
tier so the active surface stays small while history lives forever (never deleted). An
extension lets go of its own old rows in the same pass.
"""

from __future__ import annotations

from collections.abc import Callable

from .. import extensions
from ..core import faults, tally
from ..store import Store, get_store


def run_once(archive_after_days: int = 30) -> int:
    """One pass over everything this server can read. Returns rows archived."""
    return tidy(get_store(), archive_after_days)


def tidy(store: Store, archive_after_days: int = 30) -> int:
    """Archive rows superseded/forgotten longer than the window. Returns rows moved."""
    for each in extensions.installed():
        each.every_day(store)
    with store.write() as tx:
        return tx.archive_expired(archive_after_days)


def run_forever(interval_seconds: float = 86400.0, archive_after_days: int = 30) -> None:
    """Run compaction on a fixed cadence (default daily), and every minute what an extension
    looks after. Deployed as a small service or a cron; the entrypoint exposes a `compactor`
    command for this."""
    import logging
    import time

    from ..config import get_settings
    from ..logging_cfg import configure_logging

    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    log = logging.getLogger(__name__)
    installed = extensions.load(settings)
    due = time.monotonic()

    def went_well(what: Callable[[], object], fault: faults.Fault) -> bool:
        try:
            what()
            return True
        except Exception as e:
            faults.report(fault, e)
            return False

    while True:
        if time.monotonic() >= due and went_well(
                lambda: log.info("compactor archived %d superseded rows", run_once(archive_after_days)),
                faults.Fault.COMPACTION):
            due = time.monotonic() + interval_seconds
        for each in installed:
            went_well(each.every_minute, faults.Fault.ROUND)
        tally.write_all(faults.tally)
        time.sleep(min(60.0, interval_seconds))


if __name__ == "__main__":
    import os

    from ..config import get_settings

    if os.environ.get("COMPACTOR_LOOP", "").lower() in ("1", "true", "on"):
        run_forever()
    else:
        extensions.load(get_settings())
        print({"archived": run_once()})
