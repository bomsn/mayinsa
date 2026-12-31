"""The writing half of ``transfer``: a store's projects as the lines of one file."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, TextIO

from .. import extensions, names
from ..migrations.post_deploy import discover, repairs_exports
from ..store import ReadTx, Row, get_store
from ..store.sql import (
    LINK_COLUMNS,
    NICHE_COLUMNS,
    PROJECT_COLUMNS,
    TYPE_COLUMNS,
    VERSION_COLUMNS,
)
from . import slugs
from .errors import InvalidInput, NotFound

FORMAT = f"{names.APP}-export"
VERSION = 5
RECORDS = ("project", "niche", "type", "version", "link")  # and those an extension adds
TIME_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


def record_kinds() -> tuple[str, ...]:
    """The records a file of this installation is made of."""
    return RECORDS + tuple(kind for each in extensions.installed() for kind in each.records.kinds)


def time_text(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:  # the stores hand back UTC; naive means UTC (render.day)
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).strftime(TIME_FORMAT)


def _salience(value: float) -> float:
    # Postgres keeps salience as a 4-byte real (1.1 reads back 1.100000023841858),
    # SQLite as a double; six significant digits are what both hold exactly.
    return float(f"{value:.6g}")


def dumps(record: dict[str, Any]) -> str:
    """One canonical line: the same record is the same bytes from either store."""
    return json.dumps(record, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                      allow_nan=False)


@dataclass
class Export:
    records: list[dict[str, Any]]  # header, every record, end: the file's lines in order
    counts: dict[str, int]
    projects: list[str]
    # data steps this release ships that the store hasn't applied: an import of the
    # file refuses until they are (see transfer_in._check_header)
    missing_steps: list[str] = field(default_factory=list)

    def iter_lines(self) -> Iterator[str]:
        """The file's lines, one at a time (a large export is never held twice)."""
        return map(_line, self.records)

    @property
    def lines(self) -> list[str]:
        return list(self.iter_lines())


def _line(record: dict[str, Any]) -> str:
    try:
        return dumps(record)
    except ValueError as e:  # a NaN or an infinity a hand edit put there
        live = record.get("record") == "version" and record.get("expired_at") is None
        what = (f"version {record['id']} of {record['project']!r}"
                if record.get("record") == "version" else f"a {record.get('record')}")
        way = ("remove it (update the item with that metadata key as null), then export again"
               if live else "it is in an old version, which no update changes, so this file "
               "can't carry it (export the other projects)")
        raise InvalidInput(f"{what} holds a number JSON can't hold (NaN or infinite), "
                           f"which no store keeps: {way}") from e


def shipped_data_steps() -> list[str]:
    """The data steps a file's store must have had."""
    return [m.ID for m in discover() if repairs_exports(m)]


def export(projects: list[str] | None = None) -> Export:
    """The named projects (default: every project) as export lines, read in one
    snapshot: a write landing meanwhile is either wholly in the file or not at all."""
    wanted = [slugs.slugify(p) for p in projects] if projects else None
    with get_store().snapshot() as tx:
        rows = tx.all_projects()
        if wanted is not None:
            have = {r["slug"] for r in rows}
            unknown = [p for p in dict.fromkeys(wanted) if p not in have]
            if unknown:
                raise NotFound(f"no project {', '.join(repr(p) for p in unknown)} to export")
            rows = [r for r in rows if r["slug"] in set(wanted)]
        steps = tx.applied_data_steps()
        records = list(_records(tx, rows, steps))
    return Export(records=records, counts={kind: records[-1][kind] for kind in record_kinds()},
                  projects=[p["slug"] for p in rows],
                  missing_steps=[s for s in shipped_data_steps() if s not in steps])


def export_into(file: TextIO) -> None:
    """Every project, written line by line: never more than one project in memory."""
    with get_store().snapshot() as tx:
        write_all(tx, file)


def write_all(tx: ReadTx, file: TextIO) -> None:
    """The same, of what one transaction sees."""
    for record in _records(tx, tx.all_projects(), tx.applied_data_steps()):
        file.write(_line(record) + "\n")


def _records(tx: ReadTx, projects: list[Row], steps: Iterable[str]) -> Iterator[dict[str, Any]]:
    """Header, every record, end. One project's rows at a time, each turned into records at
    once: the store's rows are never all held beside the records."""
    yield {"record": "export", "format": FORMAT, "version": VERSION,
           "release": names.release(), "data_steps": sorted(steps)}
    counts: Counter[str] = Counter()
    for p in projects:
        for record in _project_records(tx, p):
            counts[record["record"]] += 1
            yield record
    yield {"record": "end", **{kind: counts[kind] for kind in record_kinds()}}


def _project_records(tx: ReadTx, p: Row) -> Iterator[dict[str, Any]]:
    slug, niches, types = p["slug"], tx.niche_rows(p["id"]), tx.type_rows(p["id"])
    niche_slug = {n["id"]: n["slug"] for n in niches}
    type_slug = {t["id"]: t["slug"] for t in types}
    added = [each.records for each in extensions.installed()]
    yield {"record": "project", **_out(p, (*PROJECT_COLUMNS, *(c for r in added for c in r.project)))}
    for n in niches:
        yield {"record": "niche", **_out(n, NICHE_COLUMNS, drop=("project_id",)), "project": slug}
    for t in types:
        yield {"record": "type", **_out(t, TYPE_COLUMNS, drop=("project_id",)), "project": slug}
    versions = tx.version_rows(p["id"])
    versions.sort(key=lambda v: (v["item_no"], v["recorded_at"], v["id"]))
    for v in versions:
        yield {"record": "version",
               **_out(v, VERSION_COLUMNS, drop=("project_id", "type_id", "niche_id")),
               "project": slug, "type": type_slug[v["type_id"]],
               "niche": niche_slug[v["niche_id"]] if v["niche_id"] else None}
    del versions
    for link in tx.link_rows(p["id"]):
        yield {"record": "link", **_out(link, LINK_COLUMNS), "project": slug}
    for records in added:
        for kind, row in records.of(tx, p, niche_slug):
            fields = tuple(c for c in records.kinds[kind] if c != "project")
            yield {"record": kind, **_out(row, fields), "project": slug}


def _out(row: Row, columns: tuple[str, ...], drop: tuple[str, ...] = ()) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for column in columns:
        if column in drop:
            continue
        value = row[column]
        if isinstance(value, datetime):
            value = time_text(value)
        elif column == "salience":
            value = _salience(value)
        elif column == "subject_keys":
            value = list(value)
        out[column] = value
    return out
