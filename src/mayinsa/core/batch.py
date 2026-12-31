"""Saving several memories in one call: each on its own, each with its own answer."""

from __future__ import annotations

from typing import Any

from .. import metering
from ..models_writes import RememberResult, WriteStatus
from . import faults
from .errors import InvalidInput, MemError
from .memories import remember

# What one entry of a batch may say about itself. Everything else (who wrote it, through
# which interface, the lint overrides) is the call's, so an entry can never claim
# another author or source.
ENTRY_FIELDS = ("type", "content", "area", "metadata", "subject", "external_id", "title", "body",
                "fields", "status", "origin", "supersedes", "check_on", "said")
MAX_BATCH = 25


def _refused(reason: str) -> RememberResult:
    return RememberResult(status=WriteStatus.rejected, reason=reason)


def remember_many(project: str, entries: list[dict[str, Any]], **common: Any) -> list[RememberResult]:
    """Save up to ``MAX_BATCH`` entries, each in its own transaction, each with its own
    result: one bad entry (a typo'd area, a lint rejection) never sinks the others."""
    if not entries:
        raise InvalidInput("entries is empty")
    if len(entries) > MAX_BATCH:
        raise InvalidInput(f"at most {MAX_BATCH} entries per call, got {len(entries)}")
    results: list[RememberResult] = []
    for entry in entries:
        unknown = sorted(set(entry) - set(ENTRY_FIELDS))
        if unknown:
            results.append(_refused(f"unknown entry field(s) {', '.join(map(repr, unknown))}; "
                                     f"an entry may set: {', '.join(ENTRY_FIELDS)}"))
            continue
        if not entry.get("type") or not entry.get("content"):
            results.append(_refused("an entry needs a type and content"))
            continue
        try:
            said = {k: v for k, v in entry.items() if k != "area"}
            results.append(remember(project=project, niche=entry.get("area"),
                                    **{**common, **said}))
        except MemError as e:
            results.append(_refused(getattr(e, "reason", None) or str(e)))
        except Exception as e:  # allow-broad: one entry's failure must not sink the batch
            if faults.is_database_away(e):
                if not any(r.id for r in results):
                    raise  # nothing was saved: an outage, said as one
                faults.report(faults.Fault.DATABASE_AWAY, e)
                if meter := metering.current():
                    meter.failed = True
                # Nobody can say whether this one arrived; saving it again finds it if so.
                return results + [_refused(
                    "not confirmed: memory became unavailable; save this entry again in a minute")
                ] * (len(entries) - len(results))
            faults.report(faults.Fault.BATCH_ENTRY, e)
            results.append(_refused(f"not saved: the server failed on this entry "
                                     f"({type(e).__name__}); the other entries are unaffected"))
    return results
