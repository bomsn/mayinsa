"""GTM convenience shapes: a thin layer over the core for the content-ledger use.

Nothing here contains business logic beyond field mapping — it renders a compact
one-liner for surfacing and stores the structured fields in metadata so find_claims
and digests work. Supports structured content-ledger and claim workflows.
"""

from __future__ import annotations

from ..models import RememberResult
from ..presets import gtm as gtm_preset
from ..store import get_store
from . import memories, taxonomy


def _render_ledger_line(fields: dict[str, str | None]) -> str:
    """A dense, paste-ready one-liner: '2026-07-02 reddit lever=own-data claim=... -> +12up'."""
    head = " ".join(x for x in (fields.get("date"), fields.get("platform")) if x)
    parts = []
    for key in ("identity", "lever", "topic", "claim", "number", "link_placement"):
        val = fields.get(key)
        if val:
            parts.append(f"{key}={val}")
    line = (head + " " + " ".join(parts)).strip()
    outcome = fields.get("outcome")
    if outcome:
        line += f" -> {outcome}"
    return line


def log_entry(
    *,
    project: str,
    date: str | None = None,
    platform: str | None = None,
    identity: str | None = None,
    lever: str | None = None,
    topic: str | None = None,
    claim: str | None = None,
    number: str | None = None,
    link_placement: str | None = None,
    outcome: str | None = None,
    niche: str | None = None,
    external_id: str | None = None,
    source: str = "api",
) -> RememberResult:
    fields = {
        "date": date, "platform": platform, "identity": identity, "lever": lever,
        "topic": topic, "claim": claim, "number": number,
        "link_placement": link_placement, "outcome": outcome,
    }
    metadata = {k: v for k, v in fields.items() if v is not None}
    content = _render_ledger_line(fields)
    # Niche defaults to the gtm/<platform> path so it nests under the gtm area and
    # context(project, niche="gtm") advertises it, niche="gtm/<platform>" loads it.
    resolved_niche = niche or (f"gtm/{platform}" if platform else None)
    # Ensure the ledger type exists as the GTM preset defines it (digest policy,
    # structured dedup keys), in any project. This is an explicit GTM write, so
    # bootstrapping is intended.
    with get_store().write() as tx:
        proj = taxonomy.ensure_project_row(tx, project)
        taxonomy.ensure_type_def(tx, proj["id"], gtm_preset.PRESET.type(gtm_preset.LEDGER))
    return memories.remember(
        project=project,
        niche=resolved_niche,
        type=gtm_preset.LEDGER,
        content=content,
        metadata=metadata,
        external_id=external_id,
        source=source,
        create_missing=True,
    )
