"""Reading an export file (core/transfer.parse): everything is checked before anything is
written, and every refusal names the line and says what is wrong. DB-free.

The file is a trust boundary: it may be cut short by a copy that stopped, come from a
newer release, or have been edited. Each case below is one way a file can be wrong, made
from one valid file by a single change."""

from __future__ import annotations

import copy
import json

import pytest

from mayinsa.core import transfer
from mayinsa.core.errors import InvalidInput
from mayinsa.names import APP

T0 = "2026-10-17T12:00:00.000000Z"
T1 = "2026-10-17T12:05:00.000000Z"
P, N, TI, TN = (f"{c * 8}-{c * 4}-4{c * 3}-8{c * 3}-{c * 12}" for c in "1234")
V1, V2, V3, V4 = (f"{c * 8}-{c * 4}-4{c * 3}-8{c * 3}-{c * 12}" for c in "5678")
_TIMES = {"created_at": T0, "updated_at": T0, "archived_at": None}


def _type(id_: str, slug: str, kind: str) -> dict:
    return {"record": "type", "project": "acme", "id": id_, "slug": slug, "kind": kind,
            "title": None, "description": None, "surfacing_policy": "on_query",
            "merge_mode": "log", "subject_keys": [], "priority": 100, "digest_n": 5,
            "char_limit": None, "content_schema": None, "metadata": {}, **_TIMES}


def _version(id_: str, item_no: int, content: str, *, expired: bool = False,
             supersedes: str | None = None, superseded_by: str | None = None,
             type_: str = "idea", status: str | None = "open") -> dict:
    return {"record": "version", "project": "acme", "id": id_, "item_no": item_no,
            "type": type_, "niche": None, "subject": None, "content": content, "body": None,
            "metadata": {}, "fields": {}, "status": status, "origin": "user",
            "client": "cli", "agent": None, "created_by": "local", "source": "cli", "external_id": None,
            "salience": 1.0, "tier": "active", "valid_from": T0, "valid_to": None,
            "recorded_at": T1 if supersedes else T0, "expired_at": T1 if expired else None,
            "supersedes_id": supersedes, "superseded_by_id": superseded_by,
            "created_at": T0, "updated_at": T0, "last_touched_at": None,
            "last_surfaced_at": None}


def valid() -> list[dict]:
    """acme: #1 with two versions, #2 merged into #1, #3 a note."""
    return [
        {"record": "export", "format": transfer.FORMAT, "version": transfer.VERSION,
         "release": "0.1.0", "data_steps": transfer.shipped_data_steps()},
        {"record": "project", "id": P, "slug": "acme", "title": "Acme", "description": None,
         "metadata": {"preset": "default"}, **_TIMES, "next_item_no": 4},
        {"record": "niche", "project": "acme", "id": N, "slug": "gtm/x", "title": None,
         "description": None, "metadata": {}, **_TIMES},
        _type(TI, "idea", "item"),
        _type(TN, "research", "note"),
        _version(V1, 1, "Ship the export command.", expired=True, superseded_by=V2),
        _version(V2, 1, "Ship the export and import commands.", supersedes=V1),
        _version(V3, 2, "Ship an export command soon.", expired=True),
        _version(V4, 3, "Exports are read in one snapshot.", type_="research", status=None),
        {"record": "link", "project": "acme", "from_item": 2, "to_item": 1,
         "kind": "merged_into", "created_by": "local", "created_at": T1},
    ]


def lines(records: list[dict], end: dict | None = None) -> list[str]:
    counts = {k: sum(r["record"] == k for r in records)
              for k in ("project", "niche", "type", "version", "link")}
    # json.dumps, not transfer.dumps: a file another tool wrote may hold what this
    # release never writes (a NaN)
    out = [json.dumps(r, sort_keys=True, ensure_ascii=False) for r in records]
    return out + [transfer.dumps(end if end is not None else {"record": "end", **counts})]


def refused(records: list[dict], match: str, end: dict | None = None) -> None:
    with pytest.raises(InvalidInput, match=match):
        transfer.parse(lines(records, end))


def test_a_valid_file_reads_whole():
    parsed = transfer.parse(lines(valid()))
    (acme,) = parsed.projects.values()
    assert acme.row["slug"] == "acme" and len(acme.versions) == 4 and len(acme.links) == 1
    assert [v["id"] for v in transfer._version_order(acme)] == [V1, V2, V3, V4]
    # as an editor or a Windows copy may leave it: a BOM, CRLF endings
    crlf = [line + "\r\n" for line in lines(valid())]
    crlf[0] = "﻿" + crlf[0]
    assert transfer.parse(crlf).projects["acme"].row["id"] == P


def test_an_export_written_before_the_rename_still_reads():
    """A backup is kept for years: a file an earlier build wrote under the product's
    former name imports as one written today, and a new export never writes it."""
    from mayinsa.names import FORMER_APPS

    old = valid()
    old[0]["format"] = f"{FORMER_APPS[0]}-export"
    assert transfer.parse(lines(old)).projects["acme"].row["id"] == P
    assert transfer.FORMAT == f"{APP}-export" != old[0]["format"]


def _set(index: int, **changes):
    def change(records):
        records[index].update(changes)
        return records
    return change


def _drop(index: int, key: str):
    def change(records):
        del records[index][key]
        return records
    return change


def _chain(records):
    """#2 merged into #1, and #1 itself merged into #3 (#1 then has no live version)."""
    records[6]["expired_at"] = T1
    return records + [{**records[9], "from_item": 1, "to_item": 3}]


CASES = {
    "another format": (_set(0, format="beads-jsonl"), rf"line 1: not a {APP} export"),
    "an unknown header field": (_set(0, branch="main"),
                                r"line 1: the export record has unknown field\(s\) branch"),
    "no release": (_set(0, release=["0.1.0"]), r"line 1: the export record names no release"),
    "a newer format version": (_set(0, version=transfer.VERSION + 1),
                               rf"format version {transfer.VERSION + 1} .* reads up to version {transfer.VERSION}"),
    "a data step the source never ran": (
        _set(0, data_steps=transfer.shipped_data_steps()[:-1]),
        r"had not applied data step\(s\) " + transfer.shipped_data_steps()[-1]),
    "a project first": (lambda r: r[1:], r'line 1: .*must start with an "export" record'),
    "an unknown record": (lambda r: r + [{"record": "tag", "name": "x"}], r"unknown record 'tag'"),
    "an unknown field": (_set(5, colour="red"), r"line 6: version record has unknown field\(s\) colour"),
    "a missing field": (_drop(6, "body"), r"line 7: version record lacks body"),
    "an uppercase id": (_set(5, id="AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA"),
                        r"line 6: version id must be a lowercase UUID"),
    "a local time": (_set(5, recorded_at="2026-10-17 12:00:00"), r"recorded_at must be a UTC time"),
    "an impossible time": (_set(5, recorded_at="2026-02-30T12:00:00.000000Z"), r"is not a real time"),
    "a NUL": (_set(6, content="Ship\x00it"), r"version content holds a NUL character"),
    "a lone surrogate": (_set(6, metadata={"k": "\ud800"}), r"not valid Unicode text"),
    "empty content": (_set(6, content="  "), r"version content must not be empty"),
    "a bool for a number": (_set(1, next_item_no=True), r"next_item_no must be a whole number"),
    "a non-finite number": (_set(6, salience=float("nan")), r"salience must be a number"),
    "nesting past the bound": (_set(6, metadata={"k": json.loads("[" * 40 + "]" * 40)}),
                               r"nested deeper than 32"),
    "a slug with capitals": (_set(1, slug="Acme"), r"'Acme' is not a slug"),
    "a niche path with an empty part": (_set(2, slug="gtm//x"), r"is not a niche path"),
    "an id twice": (_set(6, id=V1), r"id 5{8}-.* appears twice"),
    "a project twice": (lambda r: r[:2] + [r[1]] + r[2:], r"project 'acme' appears twice"),
    "a type twice": (lambda r: r[:4] + [{**r[3], "id": V4.replace("8", "9")}] + r[4:],
                     r"type 'idea' of 'acme' appears twice"),
    "a record before its project": (_set(2, project="other"), r"names project 'other' before its project"),
    "a version of a type the file lacks": (_set(6, type="plan"), r"'acme' has no type 'plan'"),
    "a version in a niche the file lacks": (_set(6, niche="gtm/y"), r"'acme' has no niche 'gtm/y'"),
    "an item number past the counter": (_set(1, next_item_no=3), r"item #3 is not below the project's next item number \(3\)"),
    "a status its kind doesn't have": (_set(6, status="retired"), r"status 'retired' isn't one a item has"),
    "a status of another kind": (lambda r: [*r[:3], _type(TI, "idea", "rule"), *r[4:]],
                                 r"status 'open' isn't one a rule has"),
    "a status on a note": (_set(8, status="open"), r"notes have no status"),
    "a successor in another item": (_set(6, supersedes_id=V3), r"supersedes_id names no other version of item #1"),
    "a successor that isn't there": (_set(5, superseded_by_id=V4.replace("8", "9")),
                                     r"superseded_by_id names no other version"),
    "two live versions of an item": (_set(5, expired_at=None, superseded_by_id=None),
                                     r"item #1 already has a live version"),
    "versions superseding each other": (_set(5, supersedes_id=V2), r"supersede each other in a loop"),
    "a link to itself": (_set(9, to_item=2), r"a link from an item to itself"),
    "a link past the counter": (_set(9, to_item=7), r"link names an item number not below 4"),
    "a merged item still live": (_set(7, expired_at=None), r"#2 is merged into #1 but still has a live version"),
    "a merge chain": (_chain, r"#2 is merged into #1, which is itself merged into #3"),
    "a link twice": (lambda r: r + [r[9]], r"link #2 -> #1 \(merged_into\) appears twice"),
    # values a store can't keep, or that break a read later, refused before a write
    "NaN in metadata": (_set(6, metadata={"score": float("nan")}),
                        r"version metadata holds a number JSON can't hold"),
    "infinity in fields": (_set(6, fields={"k": float("inf")}), r"holds a number JSON can't hold"),
    "a salience past a 4-byte real": (_set(6, salience=1e39), r"salience must be a number from 0"),
    "a salience below a 4-byte real": (_set(6, salience=1e-50), r"salience must be a number from 0"),
    "a negative salience": (_set(6, salience=-1.0), r"salience must be a number from 0"),
    "dedup keys that are no list": (_set(3, content_schema={"dedup_keys": 5}),
                                    r"type 'idea': content_schema.dedup_keys must be a list"),
    "dedup keys that are no names": (_set(3, content_schema={"dedup_keys": [["a"]]}),
                                     r"content_schema.dedup_keys must be a list"),
    "typed fields that are no map": (_set(3, content_schema={"typed_fields": "x"}),
                                     r"type 'idea': content_schema.typed_fields must map"),
    "a score out of range": (_set(6, fields={"impact": 10}), r"fields: impact must be a whole number 1-5"),
    "a score that is no number": (_set(6, fields={"effort": "high"}), r"effort must be a whole number"),
    "a field the type doesn't have": (_set(6, fields={"reach": 3}), r"fields: unknown field 'reach'"),
    "a scored_at that is no time": (_set(6, fields={"impact": 3, "scored_at": 5}),
                                    r"fields: scored_at must be a time"),
    "the old hidden key": (_set(6, subject="__singleton__"),
                           r"key '__singleton__' is an old build's hidden key"),
    "one item merged into two": (lambda r: r + [{**r[9], "to_item": 3}],
                                 r"#2 is merged into both #1 and #3"),
    # what the store keeps unique among live versions, refused in words, not by an index
    "two live entries with one key": (
        lambda r: _two_live(r, subject="pricing"),
        r"items #1 and #2 of type 'idea' are both live with the same key 'pricing'"),
    "two live entries with one external id": (
        lambda r: _two_live(r, external_id="ledger-7"),
        r"both live with the same external id 'ledger-7'"),
    "two live copies of one entry": (
        lambda r: _two_live(r, content="Ship the export AND import commands!"),
        r"items #1 and #2 of type 'idea' are both live with the same entry"),
}


def _two_live(records, **same):
    """#2 live too (unmerged), sharing something with #1 that may be live only once."""
    records[6].update(same)
    records[7].update({**same, "expired_at": None})
    return records[:9]  # without the merge link (#2 is live)


@pytest.mark.parametrize("case", sorted(CASES))
def test_a_wrong_file_is_refused_in_words(case):
    change, match = CASES[case]
    refused(change(copy.deepcopy(valid())), match + r".*nothing was imported")


def test_a_file_cut_short_is_refused():
    whole = lines(valid())
    for cut in range(1, len(whole)):
        with pytest.raises(InvalidInput, match="without its end record: it was cut short"):
            transfer.parse(whole[:cut])
    with pytest.raises(InvalidInput, match="the file is empty"):
        transfer.parse([])


def test_counts_and_lines_after_the_end_are_checked():
    refused(valid(), r"the end record counts 3 version record\(s\), the file holds 4",
            end={"record": "end", "project": 1, "niche": 1, "type": 2, "version": 3, "link": 1})
    refused(valid(), r"the end record has unknown field\(s\) tag",
            end={"record": "end", "project": 1, "niche": 1, "type": 2, "version": 4, "link": 1,
                 "tag": 0})
    with pytest.raises(InvalidInput, match=r"line 12: a record after the end record"):
        transfer.parse(lines(valid()) + [transfer.dumps(valid()[1])])
    with pytest.raises(InvalidInput, match=r"line 3: an empty line"):
        transfer.parse([*lines(valid())[:2], "", *lines(valid())[2:]])
    with pytest.raises(InvalidInput, match=r"line 2: not valid JSON"):
        transfer.parse([lines(valid())[0], "{not json"])
    # blank lines after the end are a trailing newline, not a record
    assert transfer.parse(lines(valid()) + ["", "\n"]).projects


def test_a_line_is_one_spelling_of_its_record():
    record = valid()[6]
    line = transfer.dumps(record)
    assert line == transfer.dumps(json.loads(line))
    assert " " not in line.replace(record["content"], "")
    assert list(json.loads(line)) == sorted(record)
    assert transfer.dumps({"k": "é"}) == '{"k":"é"}'  # UTF-8, not escapes


def test_an_older_builds_wide_field_range_reads_as_a_store_holds_it():
    """A build before the 2^53 bound let a type declare any whole-number range; its
    export must import (the range is narrowed as every read narrows it). A value past
    the bound is refused in words: no store ranks it exactly."""
    records = valid()
    records[3]["content_schema"] = {"typed_fields": {"reach": {"min": 0, "max": 10**18}}}
    records[6]["fields"] = {"reach": 500}
    assert transfer.parse(lines(records)).projects
    records[6]["fields"] = {"reach": 2**60}
    refused(records, r"line 7: version .*: fields: reach must be a whole number")


@pytest.mark.parametrize("change, match", [
    (lambda r: r[6].update(item_no=2**53 + 1), "line 7: .*item_no must be a whole number from 1 to"),
    (lambda r: r[1].update(next_item_no=2**63 - 1), "line 2: .*next_item_no must be a whole number"),
    (lambda r: r[9].update(from_item=2**62), "line 10: .*from_item must be a whole number"),
])
def test_item_numbers_no_store_can_hand_out_are_refused(change, match):
    records = valid()
    change(records)
    refused(records, match)
