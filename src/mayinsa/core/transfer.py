"""Export and import: some or all of a store's projects as one JSONL file, and back.

This is how memory is backed up, moved between stores (a local SQLite file and a
Postgres server, either way: a local install moving to a hosted one, or back) and
restored. An import recreates the projects exactly: every version of every item (live,
superseded, merged, forgotten) with its id, item number, times and provenance, the
links between items, the niches and types with their definitions. A hard-deleted item
has no rows left, so no export carries it and no import brings it back; a forgotten
one comes back forgotten.

The file is one JSON object per line, each saying which ``record`` it is:
  - ``export`` first: the format and its version, the release that wrote it, and the
    data steps its store had applied;
  - for each project, in slug order: the ``project``, its ``niche``s and ``type``s (slug
    order), every ``version`` (item number, save time, id) and its ``link``s;
  - ``end`` last, counting every record before it, so a file cut short (a copy that
    stopped) is refused, never half imported.
Every line is canonical JSON (sorted keys, UTF-8, times UTC with microseconds), so one
state is the same bytes whichever store holds it, and an export of an import is the
file that was imported.

Left out on purpose: the dedup hash (recomputed with the target's ids and this
release's rules), the search index and embeddings (the target's own), the audit log
(the store's operational trail: no read shows it, and its rows for purged items can
quote a reason about what was withdrawn), the post-deploy ledger (the target's own), and
the server's accounts, sessions, OAuth state, hosted per-agent keys
(``fg_agent_keys``), and operational coordination state (``fg_board``,
``fg_board_trail``, ``fg_notes``), which are not durable memory (filling an empty
project cascades any unattached broadcast notes in that project).

Into a store that already has a project of that name: one holding nothing (the
``global`` project every store starts with, or one created and never used) takes the
export's definition; one holding memories is refused unless ``replace``, which first
purges every item in it, each audited as a hard delete is. Item numbers are never
reassigned, so two histories are never mixed in one project.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from .. import identity, names
from ..config import get_settings
from ..migrations.post_deploy import discover
from ..store import ReadTx, Row, WriteTx, get_store
from ..store.sql import (
    LINK_COLUMNS,
    NICHE_COLUMNS,
    PROJECT_COLUMNS,
    TYPE_COLUMNS,
    VERSION_COLUMNS,
)
from . import dedup, hygiene, kinds, refs, taxonomy
from .errors import Conflict, InvalidInput, NotFound, Rejected

FORMAT = f"{names.APP}-export"
# What an export taken before the product's rename names its format: still imported
# (a backup is kept for years), never written.
FORMER_FORMATS = tuple(f"{former}-export" for former in names.FORMER_APPS)
VERSION = 2

_TIME_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"
_RECORDS = ("project", "niche", "type", "version", "link")
_LINK_KINDS = ("supersedes", "merged_into", "possible_dup", "relates")
_TIERS = ("active", "reference", "archive")
_POLICIES = ("always", "digest", "on_query", "reference")
_ORIGINS = ("user_verified", "user", "agent", "import", "system")
_MAX_DEPTH = 32  # nesting a stored JSON value may have (reads bound it the same way)
_MAX_INT = 2**63 - 1
_LEGACY_KEY = "__singleton__"  # stripped by Postgres' 0010 trigger, so never stored


# --------------------------------------------------------------------------- values


def _time_text(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:  # the stores hand back UTC; naive means UTC (render.day)
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).strftime(_TIME_FORMAT)


def _salience(value: float) -> float:
    # Postgres keeps salience as a 4-byte real (1.1 reads back 1.100000023841858),
    # SQLite as a double; six significant digits are what both hold exactly.
    return float(f"{value:.6g}")


def dumps(record: dict[str, Any]) -> str:
    """One canonical line: the same record is the same bytes from either store."""
    return json.dumps(record, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                      allow_nan=False)


# --------------------------------------------------------------------------- export


@dataclass
class Export:
    records: list[dict[str, Any]]  # header, every record, end: the file's lines in order
    counts: dict[str, int]
    projects: list[str]
    # data steps this release ships that the store hasn't applied: an import of the
    # file refuses until they are (see _check_header)
    missing_steps: list[str] = field(default_factory=list)

    def iter_lines(self) -> Iterator[str]:
        """The file's lines, one at a time (a large export is never held twice)."""
        for record in self.records:
            try:
                yield dumps(record)
            except ValueError as e:  # a NaN or an infinity an earlier build kept
                live = record.get("record") == "version" and record.get("expired_at") is None
                what = (f"version {record['id']} of {record['project']!r}"
                        if record.get("record") == "version" else f"a {record.get('record')}")
                way = ("remove it (update the item with that metadata key as null), then "
                       "export again" if live else
                       "it is in an old version, which no update changes, so this file can't "
                       "carry it (export the other projects)")
                raise InvalidInput(f"{what} holds a number JSON can't hold (NaN or infinite), "
                                   f"kept by an earlier build: {way}") from e

    @property
    def lines(self) -> list[str]:
        return list(self.iter_lines())


def shipped_data_steps() -> list[str]:
    return [m.ID for m in discover()]


def export(projects: list[str] | None = None) -> Export:
    """The named projects (default: every project) as export lines, read in one
    snapshot: a write landing meanwhile is either wholly in the file or not at all."""
    wanted = [taxonomy.slugify(p) for p in projects] if projects else None
    with get_store().snapshot() as tx:
        rows = tx.all_projects()
        if wanted is not None:
            have = {r["slug"] for r in rows}
            unknown = [p for p in dict.fromkeys(wanted) if p not in have]
            if unknown:
                raise NotFound(f"no project {', '.join(repr(p) for p in unknown)} to export")
            rows = [r for r in rows if r["slug"] in set(wanted)]
        steps = tx.applied_data_steps()
        records: list[dict[str, Any]] = [
            {"record": "export", "format": FORMAT, "version": VERSION,
             "release": names.release(), "data_steps": sorted(steps)}]
        counts: Counter[str] = Counter()

        def add(kind: str, record: dict[str, Any]) -> None:
            records.append({"record": kind, **record})
            counts[kind] += 1

        # one project's rows at a time, each turned into records at once: the store's
        # rows are never all held beside the records
        for p in rows:
            slug = p["slug"]
            niches, types = tx.niche_rows(p["id"]), tx.type_rows(p["id"])
            niche_slug = {n["id"]: n["slug"] for n in niches}
            type_slug = {t["id"]: t["slug"] for t in types}
            add("project", _out(p, PROJECT_COLUMNS))
            for n in niches:
                add("niche", {**_out(n, NICHE_COLUMNS, drop=("project_id",)), "project": slug})
            for t in types:
                add("type", {**_out(t, TYPE_COLUMNS, drop=("project_id",)), "project": slug})
            versions = tx.version_rows(p["id"])
            versions.sort(key=lambda v: (v["item_no"], v["recorded_at"], v["id"]))
            for v in versions:
                add("version", {**_out(v, VERSION_COLUMNS,
                                       drop=("project_id", "type_id", "niche_id")),
                                "project": slug, "type": type_slug[v["type_id"]],
                                "niche": niche_slug[v["niche_id"]] if v["niche_id"] else None})
            del versions
            for link in tx.link_rows(p["id"]):
                add("link", {**_out(link, LINK_COLUMNS), "project": slug})
    total = {kind: counts[kind] for kind in _RECORDS}
    records.append({"record": "end", **total})
    return Export(records=records, counts=total, projects=[p["slug"] for p in rows],
                  missing_steps=[s for s in shipped_data_steps() if s not in steps])


def _out(row: Row, columns: tuple[str, ...], drop: tuple[str, ...] = ()) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for column in columns:
        if column in drop:
            continue
        value = row[column]
        if isinstance(value, datetime):
            value = _time_text(value)
        elif column == "salience":
            value = _salience(value)
        elif column == "subject_keys":
            value = list(value)
        out[column] = value
    return out


# --------------------------------------------------------------------------- reading a file


class _Bad(Exception):
    """A value that doesn't fit its field (the caller adds the line and field)."""


def _text(value: Any) -> str:
    if not isinstance(value, str):
        raise _Bad("must be text")
    if "\x00" in value:
        raise _Bad("holds a NUL character, which no store keeps")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise _Bad("is not valid Unicode text (a lone surrogate)") from None
    return value


def _nonempty(value: Any) -> str:
    if not _text(value).strip():
        raise _Bad("must not be empty")
    return value


def _slug(value: Any) -> str:
    try:
        ok = taxonomy.slugify(_text(value)) == value
    except InvalidInput:
        ok = False
    if not ok:
        raise _Bad(f"{value!r} is not a slug (lowercase letters, digits and hyphens)")
    return value


def _path(value: Any) -> str:
    try:
        ok = taxonomy.slugify_path(_text(value)) == value
    except InvalidInput:
        ok = False
    if not ok:
        raise _Bad(f"{value!r} is not a niche path (slugs joined by '/')")
    return value


def _agent(value: Any) -> str:
    try:
        ok = taxonomy.slugify_agent(_text(value)) == value
    except InvalidInput:
        ok = False
    if not ok:
        raise _Bad(f"{value!r} is not an agent handle (lowercase letters, digits and hyphens, "
                   f"at most {taxonomy.MAX_NAME_CHARS} chars)")
    return value


_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z")


def _uuid(value: Any) -> str:
    if not isinstance(value, str) or not _UUID.fullmatch(value):
        raise _Bad("must be a lowercase UUID")
    return value


def _time(value: Any) -> datetime:
    if not isinstance(value, str) or not _TIME.fullmatch(value):
        raise _Bad("must be a UTC time like 2026-10-17T12:00:00.000000Z")
    try:
        return datetime.strptime(value, _TIME_FORMAT).replace(tzinfo=UTC)
    except ValueError:
        raise _Bad(f"{value!r} is not a real time") from None


def _int(low: int, high: int = _MAX_INT) -> Callable[[Any], int]:
    def check(value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise _Bad(f"must be a whole number from {low:,} to {high:,}")
        return value
    return check


# Item numbers no store can hand out are refused: a counter past them could never draw
# again, and a cursor or a reference could never name them (refs.MAX_ITEM_NO).
_ITEM_NO = _int(1, refs.MAX_ITEM_NO)


def _salience_value(value: Any) -> float:
    # what both stores hold exactly: Postgres keeps salience in a 4-byte real (it refuses
    # 1e39 and 1e-50), and the write path only ever adds 0.1 to 1.0
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or not 0 <= value <= 1e6
            or 0 < value < 1e-6):
        raise _Bad("must be a number from 0 to 1,000,000 (0, or at least 0.000001)")
    return float(value)


def _one_of(*allowed: str) -> Callable[[Any], str]:
    def check(value: Any) -> str:
        if value not in allowed:
            raise _Bad(f"must be one of {', '.join(allowed)}")
        return value
    return check


def _json_value(value: Any, depth: int = 0) -> Any:
    if depth > _MAX_DEPTH:
        raise _Bad(f"is nested deeper than {_MAX_DEPTH} levels")
    if isinstance(value, float) and not math.isfinite(value):
        # json.loads reads NaN, Infinity and 1e400 (inf); no store keeps them as JSON
        raise _Bad("holds a number JSON can't hold (NaN or infinite)")
    if isinstance(value, str):
        return _text(value)
    if isinstance(value, dict):
        for key, item in value.items():
            _text(key)
            _json_value(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _json_value(item, depth + 1)
    return value


def _object(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _Bad("must be a JSON object")
    # as a store keeps it (1e16 an integer, no -0.0): a dedup hash recomputed from it is
    # the one a write of the same value computes
    return hygiene.as_stored(_json_value(value))


def _texts(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise _Bad("must be a list of text")
    return [_text(v) for v in value]


def _optional(check: Callable[[Any], Any]) -> Callable[[Any], Any]:
    def maybe(value: Any) -> Any:
        return None if value is None else check(value)
    return maybe


_TIMES = {"created_at": _time, "updated_at": _time, "archived_at": _optional(_time)}

# What every record holds: each field, and how its value is checked. A field missing or
# one this format doesn't name refuses the file (nothing is dropped in silence).
_SCHEMA: dict[str, dict[str, Callable[[Any], Any]]] = {
    "project": {
        "id": _uuid, "slug": _slug, "title": _optional(_text),
        "description": _optional(_text), "metadata": _object, **_TIMES,
        "next_item_no": _int(1, refs.MAX_ITEM_NO + 1),
    },
    "niche": {
        "project": _slug, "id": _uuid, "slug": _path, "title": _optional(_text),
        "description": _optional(_text), "metadata": _object, **_TIMES,
    },
    "type": {
        "project": _slug, "id": _uuid, "slug": _slug, "kind": _one_of(*kinds.KINDS),
        "title": _optional(_text), "description": _optional(_text),
        "surfacing_policy": _one_of(*_POLICIES), "merge_mode": _one_of("canonical", "log"),
        "subject_keys": _texts, "priority": _int(-(2**31), 2**31 - 1),
        "digest_n": _int(-(2**31), 2**31 - 1),
        "char_limit": _optional(_int(-(2**31), 2**31 - 1)),
        "content_schema": _optional(_object), "metadata": _object, **_TIMES,
    },
    "version": {
        "project": _slug, "id": _uuid, "item_no": _ITEM_NO, "type": _slug,
        "niche": _optional(_path), "subject": _optional(_text), "content": _nonempty,
        "body": _optional(_text), "metadata": _object, "fields": _object,
        "status": _optional(_text), "origin": _one_of(*_ORIGINS),
        "client": _optional(_text), "agent": _optional(_agent),
        "created_by": _optional(_text),
        "source": _optional(_text), "external_id": _optional(_text),
        "salience": _salience_value, "tier": _one_of(*_TIERS), "valid_from": _time,
        "valid_to": _optional(_time), "recorded_at": _time, "expired_at": _optional(_time),
        "supersedes_id": _optional(_uuid), "superseded_by_id": _optional(_uuid),
        "created_at": _time, "updated_at": _time, "last_touched_at": _optional(_time),
        "last_surfaced_at": _optional(_time),
    },
    "link": {
        "project": _slug, "from_item": _ITEM_NO, "to_item": _ITEM_NO,
        "kind": _one_of(*_LINK_KINDS), "created_by": _optional(_text), "created_at": _time,
    },
}


@dataclass
class _Project:
    row: Row
    line: int
    niches: dict[str, Row] = field(default_factory=dict)
    types: dict[str, Row] = field(default_factory=dict)
    versions: list[Row] = field(default_factory=list)
    links: list[Row] = field(default_factory=list)


@dataclass
class Parsed:
    header: dict[str, Any]
    projects: dict[str, _Project]  # by slug, in file order


def _refuse(line: int, message: str) -> InvalidInput:
    return InvalidInput(f"line {line}: {message}; nothing was imported")


def parse(lines: Iterable[str]) -> Parsed:
    """Read and check a whole file before anything is written. Every refusal names the
    line and says what is wrong with it."""
    header: dict[str, Any] | None = None
    projects: dict[str, _Project] = {}
    counts: Counter[str] = Counter()
    ended = False
    ids: set[str] = set()
    number = 0
    for number, raw in enumerate(lines, start=1):
        text = raw.rstrip("\r\n")
        if number == 1:
            text = text.removeprefix("﻿")  # a BOM an editor may have added
        if ended:
            if text.strip():
                raise _refuse(number, "a record after the end record")
            continue
        if not text.strip():
            raise _refuse(number, "an empty line")
        try:
            record = json.loads(text)
        except (ValueError, RecursionError):
            raise _refuse(number, "not valid JSON") from None
        if not isinstance(record, dict) or not isinstance(record.get("record"), str):
            raise _refuse(number, 'not a record (a JSON object with a "record" field)')
        kind = record.pop("record")
        if header is None:
            if kind != "export":
                raise _refuse(number, f"not a {names.APP} export (it must start with "
                                      'an "export" record)')
            header = _check_header(record, number)
            continue
        if kind == "end":
            _check_end(record, counts, number)
            ended = True
            continue
        if kind not in _SCHEMA:
            raise _refuse(number, f"unknown record {kind!r}")
        row = _fields(kind, record, number, header["version"])
        counts[kind] += 1
        if kind == "project":
            if row["slug"] in projects:
                raise _refuse(number, f"project {row['slug']!r} appears twice")
            projects[row["slug"]] = _Project(row=row, line=number)
        else:
            owner = projects.get(row["project"])
            if owner is None:
                raise _refuse(number, f"names project {row['project']!r} before its "
                                      "project record")
            _add(owner, kind, row, number)
        if "id" in row:
            if row["id"] in ids:
                raise _refuse(number, f"id {row['id']} appears twice")
            ids.add(row["id"])
    if header is None:
        raise InvalidInput("the file is empty; nothing was imported")
    if not ended:
        raise InvalidInput(f"the file ends at line {number} without its end record: it "
                           "was cut short (an incomplete copy?); nothing was imported")
    for p in projects.values():
        _check_project(p)
    return Parsed(header=header, projects=projects)


def _check_header(record: dict[str, Any], line: int) -> dict[str, Any]:
    if record.get("format") != FORMAT and record.get("format") not in FORMER_FORMATS:
        raise _refuse(line, f"not a {names.APP} export (format {record.get('format')!r})")
    version = record.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise _refuse(line, "the export record has no format version")
    if version > VERSION:
        raise _refuse(line, f"written in format version {version} by release "
                            f"{record.get('release')!r}; this release ({names.release()}) "
                            f"reads up to version {VERSION}: upgrade it to import this file")
    unknown = sorted(set(record) - {"format", "version", "release", "data_steps"})
    if unknown:
        raise _refuse(line, f"the export record has unknown field(s) {', '.join(unknown)}")
    if not isinstance(record.get("release"), str):
        raise _refuse(line, "the export record names no release")
    steps = record.get("data_steps")
    if not isinstance(steps, list) or not all(isinstance(s, str) for s in steps):
        raise _refuse(line, "the export record lists no data steps")
    missing = [s for s in shipped_data_steps() if s not in steps]
    if missing:
        # its data predates a repair this release's stores have already had: importing
        # it as is would bring back what the repair fixed
        raise _refuse(line, f"the store it came from had not applied data step(s) "
                            f"{', '.join(missing)}; run `{names.APP}-migrate --post-deploy` "
                            "there (or start a local client on it), export again, and "
                            "import that file. If that store is gone: import this file "
                            f"into a scratch local store with release {record.get('release')} "
                            "(which wrote it), start this release's client on that store "
                            "(it runs the steps), and export it again")
    return {"version": version, "release": record.get("release"), "data_steps": steps}


def _check_end(record: dict[str, Any], counts: Counter[str], line: int) -> None:
    unknown = sorted(set(record) - set(_RECORDS))
    if unknown:
        raise _refuse(line, f"the end record has unknown field(s) {', '.join(unknown)}")
    for kind in _RECORDS:
        said = record.get(kind)
        if said != counts[kind]:
            raise _refuse(line, f"the end record counts {said!r} {kind} record(s), the "
                                f"file holds {counts[kind]}: it is incomplete or was edited")


def _fields(kind: str, record: dict[str, Any], line: int, format_version: int = VERSION) -> Row:
    schema = _SCHEMA[kind]
    if kind == "version" and format_version < 2:
        # Format v1 predates agent identity: version records carry no 'agent' field.
        schema = {k: v for k, v in schema.items() if k != "agent"}
    unknown = sorted(set(record) - set(schema))
    if unknown:
        raise _refuse(line, f"{kind} record has unknown field(s) {', '.join(unknown)} (a "
                            "newer format?)")
    missing = sorted(set(schema) - set(record))
    if missing:
        raise _refuse(line, f"{kind} record lacks {', '.join(missing)}")
    row: Row = {"line": line}
    for name, check in schema.items():
        try:
            row[name] = check(record[name])
        except _Bad as e:
            raise _refuse(line, f"{kind} {name} {e}") from None
    if kind == "version" and format_version < 2:
        row["agent"] = None
    return row


def _add(p: _Project, kind: str, row: Row, line: int) -> None:
    if kind in ("niche", "type"):
        bucket = p.niches if kind == "niche" else p.types
        if row["slug"] in bucket:
            raise _refuse(line, f"{kind} {row['slug']!r} of {p.row['slug']!r} appears twice")
        bucket[row["slug"]] = row
    elif kind == "version":
        p.versions.append(row)
    else:
        p.links.append(row)


def _check_project(p: _Project) -> None:
    """What the store's constraints and the core's rules need of one project's rows,
    checked here so a malformed file is refused in words, before a write."""
    slug, limit = p.row["slug"], p.row["next_item_no"]
    by_id = {v["id"]: v for v in p.versions}
    live: dict[int, Row] = {}
    numbers: set[int] = set()
    unique: dict[tuple, int] = {}
    for t in p.types.values():
        _check_type(t)
    for v in p.versions:
        where = f"version {v['id']}"
        t = p.types.get(v["type"])
        if t is None:
            raise _refuse(v["line"], f"{where}: {slug!r} has no type {v['type']!r}")
        if v["subject"] == _LEGACY_KEY:
            raise _refuse(v["line"], f"{where}: key {_LEGACY_KEY!r} is an old build's hidden "
                                     "key, which every store now drops; export the store "
                                     "again with this release")
        _check_fields(v, t)
        if v["niche"] is not None and v["niche"] not in p.niches:
            raise _refuse(v["line"], f"{where}: {slug!r} has no niche {v['niche']!r}")
        if v["item_no"] >= limit:
            raise _refuse(v["line"], f"{where}: item #{v['item_no']} is not below the "
                                     f"project's next item number ({limit})")
        allowed = kinds.STATUSES.get(t["kind"])
        if allowed and v["status"] not in allowed:
            raise _refuse(v["line"], f"{where}: status {v['status']!r} isn't one a "
                                     f"{t['kind']} has ({', '.join(allowed)})")
        if not allowed and v["status"] is not None:
            raise _refuse(v["line"], f"{where}: {t['kind']}s have no status")
        for pointer in ("supersedes_id", "superseded_by_id"):
            other = by_id.get(v[pointer]) if v[pointer] else None
            if v[pointer] and (other is None or other["item_no"] != v["item_no"]):
                raise _refuse(v["line"], f"{where}: {pointer} names no other version of "
                                         f"item #{v['item_no']} in {slug!r}")
        if v["expired_at"] is None:
            if v["item_no"] in live:
                raise _refuse(v["line"], f"{where}: item #{v['item_no']} already has a "
                                         "live version")
            live[v["item_no"]] = v
            _check_unique_live(p, v, t, unique)
        numbers.add(v["item_no"])
    _version_order(p)  # refuses a version chain that loops
    merged: dict[int, tuple[int, int]] = {}  # item -> (the item it went into, the line)
    seen: set[tuple[int, int, str]] = set()
    for link in p.links:
        key = (link["from_item"], link["to_item"], link["kind"])
        if key in seen:
            raise _refuse(link["line"], f"link #{key[0]} -> #{key[1]} ({key[2]}) appears twice")
        seen.add(key)
        if link["from_item"] == link["to_item"]:
            raise _refuse(link["line"], "a link from an item to itself")
        if max(link["from_item"], link["to_item"]) >= limit:
            raise _refuse(link["line"], f"link names an item number not below {limit}")
        if link["kind"] == "merged_into":
            if link["from_item"] in live:
                raise _refuse(link["line"], f"#{link['from_item']} is merged into "
                                            f"#{link['to_item']} but still has a live version")
            if link["from_item"] in merged:
                raise _refuse(link["line"], f"#{link['from_item']} is merged into both "
                                            f"#{merged[link['from_item']][0]} and "
                                            f"#{link['to_item']}")
            merged[link["from_item"]] = (link["to_item"], link["line"])
    for source, (target, line) in merged.items():
        if target in merged:  # merges point straight at the final item (_merge_link)
            raise _refuse(line, f"#{source} is merged into #{target}, which is itself "
                                f"merged into #{merged[target][0]}")


def _check_type(t: Row) -> None:
    """The parts of a type's content_schema the core reads: dedup keys (identity of a
    structured entry) and typed fields (score ranges); a malformed one would break
    every write and listing of the type."""
    schema = t["content_schema"] or {}
    keys = schema.get("dedup_keys")
    if keys is not None and (not isinstance(keys, list)
                             or not all(isinstance(k, str) and k.strip() for k in keys)):
        raise _refuse(t["line"], f"type {t['slug']!r}: content_schema.dedup_keys must be a "
                                 "list of metadata field names")
    try:
        kinds.check_field_schema(schema, declaring=False)  # a store's own, as reads take it
    except Rejected as e:
        raise _refuse(t["line"], f"type {t['slug']!r}: {e}") from None


def _check_fields(v: Row, t: Row) -> None:
    """Scores within the type's ranges (ROI divides by effort), and when they were set."""
    scores = {k: x for k, x in v["fields"].items() if k != "scored_at"}
    scored_at = v["fields"].get("scored_at")
    try:
        if any(x is None for x in scores.values()):
            raise Rejected("a field without a value")
        kinds.check_fields(scores, t["content_schema"])
    except Rejected as e:
        raise _refuse(v["line"], f"version {v['id']}: fields: {e}") from None
    if scored_at is not None and not isinstance(scored_at, str):
        raise _refuse(v["line"], f"version {v['id']}: fields: scored_at must be a time")


def _check_unique_live(p: _Project, v: Row, t: Row, seen: dict[tuple, int]) -> None:
    """What the store keeps unique among live versions: one per key (subject) and per
    external id in a type, and one per exact entry (the dedup hash: the same type, niche
    and text or ledger key; recomputed on import with this release's rules)."""
    basis, _ = dedup.derive_dedup_basis(t["content_schema"], v["metadata"], v["content"])
    entry = (v["niche"], dedup.normalize_for_hash(basis))
    for kind, key in (("key", v["subject"]), ("external id", v["external_id"]),
                      ("entry", entry)):
        if key is None:
            continue
        other = seen.setdefault((kind, v["type"], key), v["item_no"])
        if other != v["item_no"]:
            said = "" if kind == "entry" else f" {key!r}"
            raise _refuse(v["line"], f"version {v['id']}: items #{other} and #{v['item_no']} "
                                     f"of type {v['type']!r} are both live with the same "
                                     f"{kind}{said} (this release keeps one live per {kind}): "
                                     "merge one into the other where the file came from, and "
                                     "export again")


def _version_order(p: _Project) -> list[Row]:
    """Versions with every predecessor before its successors (a successor references
    it), otherwise in item, save-time and id order. A version has one predecessor, so
    walking down from the first versions reaches each once; one never reached is in a
    loop."""
    ordered = sorted(p.versions, key=lambda v: (v["item_no"], v["recorded_at"], v["id"]))
    successors: dict[str, list[Row]] = {}
    for v in ordered:
        if v["supersedes_id"]:
            successors.setdefault(v["supersedes_id"], []).append(v)
    order: list[Row] = []
    stack = [v for v in reversed(ordered) if not v["supersedes_id"]]
    while stack:
        v = stack.pop()
        order.append(v)
        stack.extend(reversed(successors.get(v["id"], [])))
    if len(order) != len(ordered):
        reached = {v["id"] for v in order}
        stuck = next(v for v in ordered if v["id"] not in reached)
        raise _refuse(stuck["line"], f"the versions of item #{stuck['item_no']} in "
                                     f"{p.row['slug']!r} supersede each other in a loop")
    return order


# --------------------------------------------------------------------------- importing


@dataclass
class ProjectReport:
    slug: str
    action: str  # created | filled (it existed, holding nothing) | replaced
    items: int
    versions: int
    links: int
    niches: int
    types: int
    purged_items: int = 0  # replace: items the project held before
    kept: list[str] = field(default_factory=list)  # the target's types/niches the file lacks
    # Versions saved or touched later than this store's clock reads (the file came from a
    # store whose clock runs ahead): listings show them as changed since they began until
    # the clock passes them. Counted so the operator hears it, never silently.
    ahead: int = 0
    ahead_seconds: float = 0.0


@dataclass
class ImportReport:
    projects: list[ProjectReport]
    dry_run: bool
    release: str | None  # the release that wrote the file


@dataclass
class _Plan:
    source: _Project
    target: Row | None  # the target's project of that slug, if it has one
    holds: bool  # ... and it holds memories
    replace: bool  # ... which are purged first
    kept_niches: list[Row]  # the target's own niches and types the file lacks: recreated
    kept_types: list[Row]   # as they were, under the file's project
    held_items: int  # replace: items the project holds now (what the purge takes)

    @property
    def kept(self) -> list[str]:
        return sorted([f"type {t['slug']}" for t in self.kept_types]
                      + [f"niche {n['slug']}" for n in self.kept_niches])


def import_(lines: Iterable[str], *, projects: list[str] | None = None,
            replace: bool = False, dry_run: bool = False,
            actor: str | None = None) -> ImportReport:
    """Import an export file's projects (``projects``: only those) in one transaction:
    every project in it, or none. ``dry_run`` checks the file and the store, writes
    nothing, and says what the import would do."""
    parsed = parse(lines)
    chosen = _choose(parsed, projects)
    store = get_store()
    if dry_run:
        with store.read() as tx:
            plans = _plans(tx, chosen, replace)
            now = tx.now()
        return _report(parsed, plans, dry_run=True, now=now, purged={
            pl.source.row["slug"]: pl.held_items for pl in plans if pl.replace})
    actor = actor or (identity.current().actor if identity.current() else None)

    def once() -> ImportReport:
        with store.write() as tx:
            for p in sorted(chosen, key=lambda p: p.row["slug"]):
                tx.lock_project(p.row["slug"])  # nothing joins a project while it is filled
            plans = _plans(tx, chosen, replace)
            purged: dict[str, int] = {}
            for plan in plans:
                if plan.replace:
                    purged[plan.source.row["slug"]] = _purge_project(tx, plan.target["id"],
                                                                     actor)
            _restore(tx, plans)
            now = tx.now()
        return _report(parsed, plans, dry_run=False, now=now, purged=purged)

    # A project the lock couldn't hold yet (it didn't exist) may be created by another
    # writer meanwhile: the import then meets its row and starts over, planning against
    # it (filling it, or refusing it in words), as every write retries a lost race.
    from .memories import _with_retries

    try:
        return _with_retries(store, once)
    except Conflict as e:
        raise Conflict("other writes kept changing the projects being imported; nothing "
                       "was imported, try again") from e


def _choose(parsed: Parsed, projects: list[str] | None) -> list[_Project]:
    if not projects:
        return list(parsed.projects.values())
    wanted = list(dict.fromkeys(taxonomy.slugify(p) for p in projects))
    unknown = [p for p in wanted if p not in parsed.projects]
    if unknown:
        raise NotFound(f"the file holds no project {', '.join(repr(p) for p in unknown)} "
                       f"(it holds {', '.join(parsed.projects) or 'none'})")
    return [parsed.projects[p] for p in wanted]


def _plans(tx: ReadTx, chosen: list[_Project], replace: bool) -> list[_Plan]:
    """A plan per project, or a refusal naming every project that already holds
    memories here (a restore of a whole store meets several at once)."""
    plans = [_plan(tx, p, replace) for p in chosen]
    purging = [pl.source.row["slug"] for pl in plans if pl.replace]
    if purging and not get_settings().allow_hard_delete:
        # --replace hard-deletes what the projects hold: the same switch gates it as
        # gates forget(hard)
        raise InvalidInput(f"--replace would hard-delete what {', '.join(map(repr, purging))} "
                           "hold, and hard delete is turned off here (ALLOW_HARD_DELETE); "
                           "nothing was imported")
    held = [pl.source.row["slug"] for pl in plans if pl.holds and not pl.replace]
    if held:
        names = ", ".join(repr(s) for s in held)
        others = [pl.source.row["slug"] for pl in plans if pl.source.row["slug"] not in held]
        raise InvalidInput(
            f"project{'s' if len(held) > 1 else ''} {names} already hold"
            f"{'' if len(held) > 1 else 's'} memories here (or did: item numbers were "
            "handed out); importing would mix two histories under the same item numbers. "
            "Import into another store, pass --replace to purge what they hold first"
            + (f", or import the others alone (--project {' --project '.join(others)})"
               if others else "") + "; nothing was imported")
    return plans


def _plan(tx: ReadTx, p: _Project, replace: bool) -> _Plan:
    slug = p.row["slug"]
    target = tx.project(slug)
    # A project that ever handed out an item number holds memories for this purpose,
    # even if every item was purged since: the file's #1 must not become what an agent
    # still holds as this project's #1 (filling is for a project never written to).
    holds = target is not None and (target["next_item_no"] > 1
                                    or tx.holds_memories(target["id"]))
    if holds and not replace:  # refused (_plans names them all); nothing more to check
        return _Plan(source=p, target=target, holds=True, replace=False, kept_niches=[],
                     kept_types=[], held_items=0)
    have_niches = tx.niche_rows(target["id"]) if target else []
    have_types = tx.type_rows(target["id"]) if target else []
    replacing = target["id"] if holds else None
    # The target's project holds nothing once a replace has purged it, so it is dropped
    # and every row the file names is created with the file's id (an export of the
    # import is the file); the target's own niches and types the file lacks are kept,
    # with their ids. What is dropped frees its ids; nothing else may hold the file's.
    kept_niches = [n for n in have_niches if n["slug"] not in p.niches]
    kept_types = [t for t in have_types if t["slug"] not in p.types]
    kept_ids = {r["id"] for r in (*kept_niches, *kept_types)}
    dropped = {r["id"] for r in (*have_niches, *have_types) if r["id"] not in kept_ids}
    if target:
        dropped.add(target["id"])
    creates = [("project", slug, p.row["id"])] + [
        (kind, s, row["id"]) for kind, rows in (("niche", p.niches), ("type", p.types))
        for s, row in rows.items()]
    versions = [v["id"] for v in p.versions]
    in_use = tx.ids_in_use([i for _, _, i in creates] + versions)
    for kind, name, id_ in creates:
        if id_ in in_use and id_ not in dropped:
            raise InvalidInput(f"this store already has a {in_use[id_]} with the id of "
                               f"{slug!r}'s {kind} {name!r}: the file came from this store, "
                               "or was imported into it before; nothing was imported")
    held = tx.version_rows(replacing) if replacing else []
    own = {v["id"] for v in held}
    taken = [i for i in versions if i in in_use and i not in own]
    if taken:
        raise InvalidInput(f"this store already holds {len(taken)} of the versions of "
                           f"{slug!r} in the file (e.g. {taken[0]}) in another project: the "
                           "file came from this store, or was imported into it before; "
                           "nothing was imported")
    return _Plan(source=p, target=target, holds=holds, replace=replacing is not None,
                 kept_niches=kept_niches, kept_types=kept_types,
                 held_items=len({v["item_no"] for v in held}))


def _purge_project(tx: WriteTx, project_id: str, actor: str | None) -> int:
    """Every item the project holds, purged as a hard delete purges one (audited, with
    what was merged into it and its links), then any link left pointing at a number
    with no rows."""
    from .memories import _purge_item

    numbers = sorted({v["item_no"] for v in tx.version_rows(project_id)})
    for n in numbers:
        if tx.item_version_ids(project_id, n):  # not already gone with an item it merged into
            _purge_item(tx, project_id, n, actor, {"reason": "import_replace"})
    leftover = sorted({n for link in tx.link_rows(project_id)
                       for n in (link["from_item"], link["to_item"])})
    if leftover:
        tx.drop_links(project_id, leftover)
    return len(numbers)


def _restore(tx: WriteTx, plans: list[_Plan]) -> None:
    """Every project's definitions, then every version of all of them in one bulk load
    (a store indexes a large load best in one go), then the links between versions and
    between items."""
    versions: list[tuple[Row, bytes]] = []
    now = tx.now()
    for plan in plans:
        p = plan.source
        project_id = p.row["id"]
        project = dict(p.row)
        if plan.target is not None:
            # Numbers it handed out (and purged) are never reused. The row records when
            # this import filled it: its items carry the file's older times, so a listing
            # of it that began before would read them as untouched and could miss them;
            # its cursors are refused instead (items._listing_cursor).
            project["next_item_no"] = max(project["next_item_no"], plan.target["next_item_no"])
            project["updated_at"] = now
            tx.drop_empty_project(plan.target["id"])
        else:  # a file from a store whose clock ran ahead must not read as a later restore
            project["updated_at"] = min(project["updated_at"], now)
        tx.restore_project(project)
        for row in (*plan.kept_niches, *p.niches.values()):
            tx.restore_niche({**row, "project_id": project_id})
        for row in (*plan.kept_types, *p.types.values()):
            tx.restore_type({**row, "project_id": project_id})
        for v in _version_order(p):
            t = p.types[v["type"]]
            niche_id = p.niches[v["niche"]]["id"] if v["niche"] else None
            basis, _ = dedup.derive_dedup_basis(t["content_schema"], v["metadata"],
                                                v["content"])
            row = {**v, "project_id": project_id, "type_id": t["id"], "niche_id": niche_id}
            versions.append((row, dedup.compute_dedup_hash(project_id, t["id"], niche_id,
                                                           basis)))
    tx.restore_versions(versions)
    tx.set_successors([(v["id"], v["superseded_by_id"]) for plan in plans
                       for v in plan.source.versions if v["superseded_by_id"]])
    for plan in plans:
        tx.restore_links(plan.source.row["id"], plan.source.links)


def _report(parsed: Parsed, plans: list[_Plan], *, dry_run: bool, now: datetime,
            purged: dict[str, int]) -> ImportReport:
    out = []
    for plan in plans:
        p = plan.source
        action = ("created" if plan.target is None
                  else "replaced" if plan.replace else "filled")
        leads = [(max(v["recorded_at"], v["last_touched_at"] or v["recorded_at"]) - now)
                 .total_seconds() for v in p.versions]
        leads = [s for s in leads if s > 0]
        out.append(ProjectReport(
            slug=p.row["slug"], action=action, items=len({v["item_no"] for v in p.versions}),
            versions=len(p.versions), links=len(p.links), niches=len(p.niches),
            types=len(p.types), purged_items=purged.get(p.row["slug"], 0), kept=plan.kept,
            ahead=len(leads), ahead_seconds=max(leads, default=0.0)))
    return ImportReport(projects=out, dry_run=dry_run, release=parsed.header["release"])
