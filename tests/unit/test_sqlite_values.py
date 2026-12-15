"""The SQLite store's value handling, DB-free: what a URL names, how times are written
(text order must be time order), how JSON keys are ordered (as jsonb hands them back),
and how a search query is built from the user's words (never FTS5 syntax)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone

import pytest

from mayinsa.store.sqlite import from_text, fts_query, json_text, path_of, to_json, to_text


def test_the_store_never_rewrites_a_versions_content_in_place():
    """The SQLite trigram index (fg_memory_trigrams) is written when a version is
    inserted; it stays exact because content is never updated afterwards (an edit is a
    new version). An UPDATE of content would leave stale trigrams and miss matches."""
    import re
    from pathlib import Path

    source = (Path(__file__).resolve().parents[2] / "src" / "mayinsa" / "store" /
              "sqlite.py").read_text(encoding="utf-8")
    updates = re.findall(r"UPDATE fg_memories SET[^\"]*", source)
    assert updates and not [u for u in updates if re.search(r"\bcontent\s*=", u)]


def test_a_sqlite_url_names_a_file():
    assert path_of("sqlite:///data/fg.db") == "data/fg.db"
    assert path_of("sqlite:////var/lib/fg.db") == "/var/lib/fg.db"
    assert path_of("sqlite:///C:/Users/me/fg.db") == "C:/Users/me/fg.db"
    assert path_of("postgresql://u:p@127.0.0.1:5432/fg") is None
    for private in ("sqlite:///:memory:", "sqlite:///", "sqlite:///file:x?mode=memory"):
        with pytest.raises(ValueError, match="does not name a database file"):
            path_of(private)


def test_times_are_utc_text_that_sorts_as_time():
    t = datetime(2026, 10, 10, 12, 0, 0, 5, tzinfo=UTC)
    assert to_text(t) == "2026-10-10T12:00:00.000005Z"
    assert from_text(to_text(t)) == t
    # another zone and a naive time (UTC, as render.day reads it) land on the same text
    assert to_text(t.astimezone(timezone(timedelta(hours=-5)))) == to_text(t)
    assert to_text(t.replace(tzinfo=None)) == to_text(t)
    # fixed width: text order is time order, across a second boundary and a year
    times = [t, t + timedelta(microseconds=999_995), t + timedelta(seconds=1),
             datetime(2027, 1, 1, tzinfo=UTC)]
    assert sorted(to_text(x) for x in times) == [to_text(x) for x in times]
    # the schema's default (millisecond precision, padded) has the same shape
    assert len("2026-10-10T12:00:00.123" + "000Z") == len(to_text(t))


def test_json_keys_come_back_in_jsonb_order():
    stored = to_json({"topic": "x", "zz": 1, "a": {"bb": 2, "a": 1}, "é": 0})
    # shorter keys first (by bytes: 'é' is two), then bytewise, nested objects too
    assert list(json.loads(stored)) == ["a", "zz", "é", "topic"]
    assert list(json.loads(stored)["a"]) == ["a", "bb"]


def test_json_text_reads_like_postgres_arrow():
    doc = json.dumps({"s": "text", "n": 42, "f": 1.5, "b": True, "null": None,
                      "o": {"k": [1, 2]}})
    assert [json_text(doc, k) for k in ("s", "n", "f", "b", "null", "o", "missing")] == [
        "text", "42", "1.5", "true", None, '{"k": [1, 2]}', None]
    assert json_text(None, "s") is None


def test_numbers_are_written_as_jsonb_prints_them():
    """Postgres keeps a JSON number as a numeric and prints it in plain digits with the
    scale it was written with, never a signed zero (checked against the real thing in
    tests/integration/test_json_values.py)."""
    cases = [(1e16, "10000000000000000"), (1.5e30, "1500000000000000000000000000000"),
             (1e-07, "0.0000001"), (-1.25e-05, "-0.0000125"), (-0.0, "0.0"), (0.0, "0.0"),
             (123.0, "123.0"), (2.5, "2.5"), (0.1, "0.1"), (7, "7"), (-0, "0"),
             (2**70, str(2**70))]
    for value, text in cases:
        assert to_json([value]) == f"[{text}]", value
    assert json.loads(to_json({"x": 1e16}))["x"] == 10**16  # an int, as Postgres returns it
    assert to_json({"a": True, "b": None, "c": "q\"é\n", "d": [1, {"e": 1.0}]}) == (
        '{"a": true, "b": null, "c": "q\\"é\\n", "d": [1, {"e": 1.0}]}')
    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError):
            to_json({"x": bad})
    assert json_text(to_json({"x": 1e-07, "o": {"y": 1e16}}), "x") == "0.0000001"
    assert json_text(to_json({"o": {"y": 1e16}}), "o") == '{"y": 10000000000000000}'


def test_only_a_missing_module_reads_as_no_fts5():
    """A read-only file or folder fails the FTS5 probe too; saying "no FTS5" then sent
    people after the wrong problem."""
    import sqlite3

    from mayinsa.store.sqlite import _require_features

    class Conn:  # a connection whose FTS5 probe fails as the given SQLite error says
        def __init__(self, error: str) -> None:
            self.error = error

        def execute(self, sql: str):
            if "fts5" in sql:
                raise sqlite3.OperationalError(self.error)
            return sqlite3.connect(":memory:").execute(sql)

    with pytest.raises(RuntimeError, match="no FTS5"):
        _require_features(Conn("no such module: fts5"))
    with pytest.raises(sqlite3.OperationalError, match="attempt to write a readonly database"):
        _require_features(Conn("attempt to write a readonly database"))


def test_a_search_query_is_only_the_users_words():
    assert fts_query("Reddit launch") == '"reddit" OR "launch"'
    # operators, quotes, column filters and wildcards are not words
    # each word is one alternative; a quoted span and a joined word are phrases
    assert fts_query('"NEAR(a b)" -c summary:d e* ^f {body}:g') == (
        '"near a b" OR "c" OR "summary d" OR "e" OR "f" OR "body g"')
    assert fts_query("platform_source_shifts 2026-07-08 x") == (
        '"platform source shifts" OR "2026 07 08" OR "x"')
    assert fts_query('"brand voice" banned') == '"brand voice" OR "banned"'
    # a leading '-' is not NOT, and a stray quote is not a phrase
    assert fts_query('"a -b" --- "" - okapi"') == '"a b" OR "okapi"'
    # FTS5's operators are English stop words: a query keeps only its other words
    assert fts_query("okapi AND NOT pricing") == '"okapi" OR "pricing"'
    assert fts_query("AND OR NOT") is None
    assert fts_query("the and of") is None  # stop words only: nothing to match terms on
    assert fts_query("launch launch Launch") == '"launch"'
    assert fts_query("launch", column="summary") == 'summary : ("launch")'
    assert fts_query("ünïcode café") == '"ünïcode" OR "café"'
