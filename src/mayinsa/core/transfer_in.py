"""Reads an export (its format: transfer.py) and checks all of it before anything is written.
Every refusal names the line and says what is wrong with it."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from .. import extensions, names
from ..migrations.post_deploy import m2026_12_31_notes_saved_as_rules as saved_as_rules
from ..store import Row
from . import kinds, refs
from .errors import InvalidInput
from .transfer_checks import ProjectRecords, check_project, refuse
from .transfer_fields import (
    agent_value as _agent,
    Bad as _Bad,
    day_value as _day,
    ITEM_NO as _ITEM_NO,
    json_object as _object,
    nonempty as _nonempty,
    one_of as _one_of,
    optional as _optional,
    path_value as _path,
    paths as _paths,
    salience_value as _salience_value,
    slug_value as _slug,
    text_value as _text,
    texts as _texts,
    time_value as _time,
    uuid_value as _uuid,
    whole as _int,
)
from .transfer_out import FORMAT, RECORDS, VERSION, shipped_data_steps

_LINK_KINDS = ("supersedes", "merged_into", "possible_dup", "relates")
_TIERS = ("active", "reference", "archive")
_POLICIES = ("always", "digest", "on_query", "reference")
_ORIGINS = ("user_verified", "user", "agent", "import", "system")

_Checks = Mapping[str, Callable[[Any], Any]]
_TIMES = {"created_at": _time, "updated_at": _time, "archived_at": _optional(_time)}

# What every record holds: each field, and how its value is checked. A field missing or
# one this format doesn't name refuses the file (nothing is dropped in silence).
_SCHEMA: dict[str, _Checks] = {
    "project": {
        "id": _uuid, "slug": _slug, "title": _optional(_text),
        "description": _optional(_text), "metadata": _object, **_TIMES,
        "next_item_no": _int(1, refs.MAX_ITEM_NO + 1),
    },
    "niche": {
        "project": _slug, "id": _uuid, "slug": _path, "title": _optional(_text),
        "description": _optional(_text), "metadata": _object, "old_paths": _paths, **_TIMES,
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
        "title": _optional(_nonempty), "body": _optional(_text),
        "metadata": _object, "fields": _object, "status": _optional(_text),
        "origin": _one_of(*_ORIGINS), "client": _optional(_text), "agent": _optional(_agent),
        "created_by": _optional(_text), "source": _optional(_text), "external_id": _optional(_text),
        "salience": _salience_value, "tier": _one_of(*_TIERS), "valid_from": _time,
        "valid_to": _optional(_time), "recorded_at": _time, "expired_at": _optional(_time),
        "supersedes_id": _optional(_uuid), "superseded_by_id": _optional(_uuid),
        "created_at": _time, "updated_at": _time,
        "last_touched_at": _optional(_time), "last_surfaced_at": _optional(_time),
        "check_on": _optional(_day), "said": _optional(_nonempty),
    },
    "link": {
        "project": _slug, "from_item": _ITEM_NO, "to_item": _ITEM_NO,
        "kind": _one_of(*_LINK_KINDS), "created_by": _optional(_text), "created_at": _time,
    },
}


@dataclass
class Parsed:
    header: dict[str, Any]
    projects: dict[str, ProjectRecords]  # by slug, in file order
    left_out: str  # what the file holds and this installation has no place for ("": nothing)


def parse(lines: Iterable[str], *, leave_out: bool = False) -> Parsed:
    file = _File()
    number = 0
    for number, raw in enumerate(lines, start=1):
        file.take(number, raw.rstrip("\r\n"))
    if file.header is None:
        raise InvalidInput("the file is empty; nothing was imported")
    if not file.ended:
        raise InvalidInput(f"the file ends at line {number} without its end record: it "
                           "was cut short (an incomplete copy?); nothing was imported")
    left_out = ", ".join(f"{n:,} {what}" for what, n in file.no_place.items())
    if left_out and not leave_out:
        raise InvalidInput(f"the file also holds what this installation has no place for "
                           f"({left_out}); nothing was imported. Import it where that is kept, "
                           "or bring in everything else without it (--leave-out)")
    for p in file.projects.values():
        if saved_as_rules.ID not in file.header["data_steps"]:
            saved_as_rules.on_import(p.types, p.versions)
        check_project(p)
    return Parsed(header=file.header, projects=file.projects, left_out=left_out)


class _File:
    """What was read of the file so far, a line at a time."""

    def __init__(self) -> None:
        self.header: dict[str, Any] | None = None
        self.projects: dict[str, ProjectRecords] = {}
        self.ended = False
        self.no_place: Counter[str] = Counter()  # what nobody here keeps, and how many
        self._counts: Counter[str] = Counter()
        self._ids: set[str] = set()
        records = [each.records for each in extensions.installed()]
        self._schema = {**_SCHEMA, **{kind: checks for r in records
                                      for kind, checks in r.kinds.items()}}
        self._more = {name: said for r in records for name, said in r.project.items()}

    def take(self, line: int, text: str) -> None:
        if line == 1:
            text = text.removeprefix("\ufeff")  # a BOM an editor may have added
        if self.ended:
            if text.strip():
                raise refuse(line, "a record after the end record")
            return
        kind, record = _read(line, text)
        if self.header is None:
            if kind != "export":
                raise refuse(line, f"not a {names.APP} export (it must start with "
                                   'an "export" record)')
            self.header = _check_header(record, line)
        elif kind == "end":
            _check_end(record, self._counts, line)
            self.ended = True
        else:
            self._counts[kind] += 1
            self._keep(kind, record, line)

    def _keep(self, kind: str, record: dict[str, Any], line: int) -> None:
        if kind not in self._schema:
            if str(record.get("project")) not in self.projects:
                raise refuse(line, f"unknown record {kind!r}")
            self.no_place[kind] += 1
            return
        added = self._added_fields(record, line) if kind == "project" else {}
        row = _fields(kind, self._schema[kind], record, line) | added
        if kind == "project":
            if row["slug"] in self.projects:
                raise refuse(line, f"project {row['slug']!r} appears twice")
            self.projects[row["slug"]] = ProjectRecords(row=row, line=line)
        else:
            owner = self.projects.get(row["project"])
            if owner is None:
                raise refuse(line, f"names project {row['project']!r} before its "
                                   "project record")
            _add(owner, kind, row, line)
        if "id" in row:
            if row["id"] in self._ids:
                raise refuse(line, f"id {row['id']} appears twice")
            self._ids.add(row["id"])

    def _added_fields(self, record: dict[str, Any], line: int) -> Row:
        """Takes out of a project's record what is not this package's: the fields of an
        installed extension, checked. One nobody here knows counts as having no place."""
        row = {name: default for name, (_, default) in self._more.items()}
        for name in sorted(set(record) - set(_SCHEMA["project"])):
            value = record.pop(name)
            if name in self._more:
                row[name] = _checked("project", name, self._more[name][0], value, line)
            else:
                self.no_place[f"project field {name}"] += 1
        return row


def _read(line: int, text: str) -> tuple[str, dict[str, Any]]:
    """One line's record: which it is, and what it holds beside that."""
    if not text.strip():
        raise refuse(line, "an empty line")
    try:
        record = json.loads(text)
    except (ValueError, RecursionError):
        raise refuse(line, "not valid JSON") from None
    if not isinstance(record, dict) or not isinstance(record.get("record"), str):
        raise refuse(line, 'not a record (a JSON object with a "record" field)')
    return record.pop("record"), record


def _check_header(record: dict[str, Any], line: int) -> dict[str, Any]:
    if record.get("format") != FORMAT:
        raise refuse(line, f"not a {names.APP} export (format {record.get('format')!r})")
    version = record.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise refuse(line, "the export record has no format version")
    if version != VERSION:
        raise refuse(line, f"written in format version {version} by release "
                           f"{record.get('release')!r}; this release ({names.release()}) "
                           f"reads version {VERSION}: import it with the release that wrote it, "
                           "or a newer one")
    unknown = sorted(set(record) - {"format", "version", "release", "data_steps"})
    if unknown:
        raise refuse(line, f"the export record has unknown field(s) {', '.join(unknown)}")
    if not isinstance(record.get("release"), str):
        raise refuse(line, "the export record names no release")
    steps = record.get("data_steps")
    if not isinstance(steps, list) or not all(isinstance(s, str) for s in steps):
        raise refuse(line, "the export record lists no data steps")
    missing = [s for s in shipped_data_steps() if s not in steps]
    if missing:
        # its data predates a repair this release's stores have already had: importing
        # it as is would bring back what the repair fixed
        raise refuse(line, f"the store it came from had not applied data step(s) "
                           f"{', '.join(missing)}; bring that store to the last release "
                           f"that opens it, run `{names.APP}-migrate --post-deploy` there "
                           "(a local client runs the steps as it starts), and export it "
                           "again. If that store is gone, import this file into a new one "
                           f"with release {record.get('release')}, which wrote it, and "
                           "do the same there")
    return {"version": version, "release": record.get("release"), "data_steps": steps}


def _check_end(record: dict[str, Any], counts: Counter[str], line: int) -> None:
    for kind in dict.fromkeys((*RECORDS, *counts, *record)):
        said = record.get(kind)
        if said != counts[kind]:
            raise refuse(line, f"the end record counts {said!r} {kind} record(s), the "
                               f"file holds {counts[kind]}: it is incomplete or was edited")


def _checked(kind: str, name: str, check: Callable[[Any], Any], value: Any, line: int) -> Any:
    try:
        return check(value)
    except _Bad as e:
        raise refuse(line, f"{kind} {name} {e}") from None


def _fields(kind: str, checks: _Checks, record: dict[str, Any], line: int) -> Row:
    unknown = sorted(set(record) - set(checks))
    if unknown:
        raise refuse(line, f"{kind} record has unknown field(s) {', '.join(unknown)} (a "
                           "newer format?)")
    missing = sorted(set(checks) - set(record))
    if missing:
        raise refuse(line, f"{kind} record lacks {', '.join(missing)}")
    row: Row = {"line": line}
    for name, check in checks.items():
        row[name] = _checked(kind, name, check, record[name], line)
    return row


def _add(p: ProjectRecords, kind: str, row: Row, line: int) -> None:
    if kind in ("niche", "type"):
        bucket = p.niches if kind == "niche" else p.types
        if row["slug"] in bucket:
            raise refuse(line, f"{kind} {row['slug']!r} of {p.row['slug']!r} appears twice")
        bucket[row["slug"]] = row
    elif kind == "version":
        p.versions.append(row)
    elif kind == "link":
        p.links.append(row)
    else:
        p.added.setdefault(kind, []).append(row)
