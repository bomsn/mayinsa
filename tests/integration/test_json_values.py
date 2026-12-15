"""JSON values an agent writes read back the same from either store, and a number JSON
can't hold is refused in words on every write path.

Postgres keeps a JSON number as a numeric (jsonb): ``1e16`` comes back as the integer
10000000000000000, ``-0.0`` as 0.0. The SQLite store writes numbers the same way, so a
value is the same after a move between stores and on either one.
"""

from __future__ import annotations

import json
import random

import pytest

from mayinsa.core import service
from mayinsa.core.errors import InvalidInput
from mayinsa.store.sqlite import to_json

ODD = {"big": 1e16, "huge": 1.5e30, "tiny": 1e-07, "neg": -1.25e-05, "negzero": -0.0,
       "whole": 123.0, "half": 2.5, "int": 7, "deep": {"x": [1e16, -0.0, 0.1]}}
# What Postgres hands back for ODD, value and type (psycopg reads jsonb with json.loads).
READ_BACK = {"big": 10**16, "huge": 1500000000000000000000000000000, "tiny": 1e-07,
             "neg": -1.25e-05, "negzero": 0.0, "whole": 123.0, "half": 2.5, "int": 7,
             "deep": {"x": [10**16, 0.0, 0.1]}}


def _typed(value):
    """A value with each number's type spelled out, so 1e16 and 10**16 differ."""
    if isinstance(value, dict):
        return {k: _typed(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_typed(v) for v in value]
    return (type(value).__name__, repr(value))


def test_numbers_read_back_as_postgres_returns_them(project):
    saved = service.remember(project=project, niche=None, type="research",
                             content="Odd numbers in metadata read back the same everywhere",
                             metadata=ODD)
    assert saved.status.value == "stored", saved.reason
    got = service.get_items([saved.item], project=project).items[0].metadata
    assert _typed(got) == _typed(READ_BACK)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")],
                         ids=["nan", "inf", "-inf"])
def test_a_number_json_cant_hold_is_refused_in_words(project, bad):
    r = service.remember(project=project, niche=None, type="research",
                         content="A probe with a number JSON has no spelling for",
                         metadata={"x": {"y": [bad]}})
    assert r.status.value == "rejected" and "NaN or infinite" in r.reason
    ok = service.remember(project=project, niche=None, type="research",
                          content="A probe that is stored and then edited")
    edit = service.update(ok.item, project=project, metadata={"x": bad})
    assert edit.status.value == "rejected" and "NaN or infinite" in edit.reason
    batch = service.remember_many(project, [{"type": "research", "content": "Batch probe one",
                                             "metadata": {"x": bad}}])
    assert batch[0].status.value == "rejected" and "NaN or infinite" in batch[0].reason
    with pytest.raises(InvalidInput, match="NaN or infinite"):
        service.create_type(project, "weird", kind="note", content_schema={"x": bad})


def test_a_write_keys_on_the_value_the_store_keeps(project):
    """A ledger entry's identity is its key fields' values: written as 1e16 or as
    10000000000000000 it is the same entry (the store keeps one value), so the second
    write finds the first instead of adding a twin."""
    service.create_type(project, "probe-ledger", kind="record",
                        content_schema={"dedup_keys": ["n", "platform"]})
    first = service.remember(project=project, niche=None, type="probe-ledger",
                             content="Reach measured for the launch post",
                             metadata={"n": 10**16, "platform": "x"})
    again = service.remember(project=project, niche=None, type="probe-ledger",
                             content="Reach measured for the launch post",
                             metadata={"n": 1e16, "platform": "x"})
    assert first.status.value == "stored"
    assert (again.status.value, again.item) == ("deduped", first.item)


def test_the_values_a_write_takes_are_those_jsonb_hands_back():
    from mayinsa.core.hygiene import as_stored

    got = as_stored(ODD)
    assert _typed(got) == _typed(READ_BACK)
    assert as_stored({"t": True, "s": "1e16", "none": None, "n": [1.5, -0.0]}) == {
        "t": True, "s": "1e16", "none": None, "n": [1.5, 0.0]}


@pytest.mark.sqlite_only
def test_a_nan_an_earlier_build_kept_is_said_in_words_and_can_be_removed(project):
    """Only a SQLite file an earlier build wrote can hold one (Postgres never could):
    every new version carries metadata over, so a write would fail on it; it is refused
    in words instead, naming the way out, and an export says which version holds it."""
    from mayinsa.core import transfer
    from tests.sql import fetch_one, tx

    item = service.remember(project=project, niche=None, type="research",
                            content="A note an earlier build saved with a NaN in it",
                            metadata={"x": 1, "keep": "yes"})
    row = fetch_one("SELECT id::text AS id FROM fg_memories WHERE expired_at IS NULL "
                    "AND project_id = (SELECT id FROM fg_projects WHERE slug = %s)", (project,))
    with tx() as cur:
        cur.execute("UPDATE fg_memories SET metadata = %s WHERE id = %s",
                    ('{"x": NaN, "keep": "yes"}', row["id"]))
    with pytest.raises(InvalidInput, match="holds a number JSON can't hold.*export again"):
        list(transfer.export([project]).iter_lines())
    said = service.update(item.item, project=project, body="More detail.")
    assert said.status.value == "rejected" and "send that key as null" in said.reason
    fixed = service.update(item.item, project=project, metadata={"x": None})
    assert fixed.status.value == "updated"
    assert service.get_items([item.item], project=project).items[0].metadata == {"keep": "yes"}


@pytest.mark.postgres_only
def test_the_sqlite_writer_spells_json_exactly_as_jsonb_does(db):
    """Byte for byte against Postgres itself, on every shape of float a write can carry."""
    from mayinsa.db import cursor

    rng = random.Random(83)
    values = [0.0, -0.0, 1e16, 1e-07, 123.0, 0.1, 2**70, 5e-324, 1.7976931348623157e308,
              -2.2250738585072014e-308, 1e21, 1e22, 9007199254740993.0]
    values += [rng.uniform(-1e6, 1e6) for _ in range(300)]
    values += [rng.choice([-1, 1]) * 10 ** rng.uniform(-30, 30) for _ in range(600)]
    values += [float(rng.randint(-10**18, 10**18)) for _ in range(100)]
    docs = [{"v": v, "list": [v, {"k": v}], "é": "x", "ab": None, "b": True} for v in values]
    with cursor() as cur:
        for doc in docs:
            cur.execute("SELECT %s::jsonb::text AS t", (json.dumps(doc),))
            assert cur.fetchone()["t"] == to_json(doc), doc
