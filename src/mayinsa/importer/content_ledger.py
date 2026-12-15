"""Import an existing local content-ledger into the service (idempotent).

Accepts a markdown table or CSV. Column headers are fuzzily mapped to ledger
fields. Each row is written via log_entry with a stable external_id (hash of the
raw row), so re-running the import adds nothing (safe no-op).
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
from pathlib import Path

from ..core.gtm import log_entry

# A "content-log" line: `YYYY-MM-DD | platform/account | lever | finding | link | outcome`
# (no leading pipe; platform and account joined by "/").
_CONTENT_LOG_ROW = re.compile(r"^\s*\d{4}-\d{2}-\d{2}\s*\|")

# header synonym -> canonical ledger field
_FIELD_MAP = {
    "date": "date",
    "platform": "platform",
    "channel": "platform",
    "identity": "identity",
    "account": "identity",
    "lever": "lever",
    "topic": "topic",
    "finding": "topic",
    "finding/topic": "topic",
    "claim": "claim",
    "key claim": "claim",
    "key claim/number": "claim",
    "number": "number",
    "metric": "number",
    "link": "link_placement",
    "link placement": "link_placement",
    "link_placement": "link_placement",
    "outcome": "outcome",
    "result": "outcome",
}


def _canon_header(h: str) -> str | None:
    return _FIELD_MAP.get(h.strip().lower())


def _row_id(cells: list[str]) -> str:
    return hashlib.sha1("|".join(c.strip() for c in cells).encode("utf-8")).hexdigest()[:20]


def _parse_markdown_table(text: str) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    header: list[str] | None = None
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if set("".join(cells)) <= set("-: "):  # separator row
            continue
        if header is None:
            header = cells
            continue
        record = dict(zip(header, cells, strict=False))
        record["__raw_id__"] = _row_id(cells)
        rows.append(record)
    return rows


def _parse_csv(text: str) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    reader = csv.reader(io.StringIO(text))
    header: list[str] | None = None
    for cells in reader:
        if not any(c.strip() for c in cells):
            continue
        if header is None:
            header = cells
            continue
        record = dict(zip(header, cells, strict=False))
        record["__raw_id__"] = _row_id(cells)
        rows.append(record)
    return rows


def _parse_content_log(text: str) -> list[dict[str, str]]:
    """Parse a pipe-delimited `content-log.md` ledger. Returns records keyed by canonical
    field names (self-mapped by _FIELD_MAP). The finding becomes `claim` so each same-
    day/same-platform entry stays distinct (dedup keys are date+platform+claim)."""
    rows: list[dict[str, str]] = []
    for line in text.splitlines():
        s = line.strip()
        if not _CONTENT_LOG_ROW.match(s):
            continue
        # Cap at 6 fields (date|platform/account|lever|finding|link|outcome): a literal
        # pipe inside a finding/outcome stays in the last field instead of shifting every
        # downstream column and silently corrupting link/outcome.
        cells = [c.strip() for c in s.split("|", 5)]
        platform, _, identity = (cells[1] if len(cells) > 1 else "").partition("/")
        rec = {
            "date": cells[0],
            "platform": platform.strip(),
            "identity": identity.strip(),
            "lever": cells[2] if len(cells) > 2 else "",
            "claim": cells[3] if len(cells) > 3 else "",          # the finding (dedup key)
            "link_placement": cells[4] if len(cells) > 4 else "",
            "outcome": cells[5] if len(cells) > 5 else "",
            "__raw_id__": _row_id(cells),
        }
        rows.append({k: v for k, v in rec.items() if v})
    return rows


def import_file(*, project: str, path: str, platform_default: str | None = None) -> dict:
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"ledger file not found: {path}")
    text = p.read_text(encoding="utf-8")
    if p.suffix.lower() == ".csv":
        raw_rows = _parse_csv(text)
    else:
        raw_rows = _parse_content_log(text) or _parse_markdown_table(text)

    counts = {"stored": 0, "deduped": 0, "updated": 0, "rejected": 0, "total": 0}
    for raw in raw_rows:
        fields: dict[str, str] = {}
        for header, value in raw.items():
            if header == "__raw_id__" or not value:
                continue
            canon = _canon_header(header)
            if canon:
                fields[canon] = value
        if not fields:
            continue
        counts["total"] += 1
        result = log_entry(
            project=project,
            date=fields.get("date"),
            platform=fields.get("platform") or platform_default,
            identity=fields.get("identity"),
            lever=fields.get("lever"),
            topic=fields.get("topic"),
            claim=fields.get("claim"),
            number=fields.get("number"),
            link_placement=fields.get("link_placement"),
            outcome=fields.get("outcome"),
            external_id=f"ledger:{raw['__raw_id__']}",
            source="importer",
        )
        counts[result.status.value] = counts.get(result.status.value, 0) + 1
    return {"project": project, "path": str(p), **counts}
