"""The opt-in semantic backend finds by meaning, only what is near enough, and applies the same
filters as the default one: a status filter must hold for the vector half of a hybrid search too,
or search(status='open') returns finished work whenever embeddings are on."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import psycopg
import pytest

from mayinsa.names import APP
from tests.conftest import _TEST_DB

pytestmark = pytest.mark.postgres_only  # the pgvector extension

_PROBE = Path(__file__).with_name("_pgvector_probe.py")


@pytest.fixture()
def vector_db(db):
    # the test database (the db fixture made it) is the connection that creates and drops
    # this one, so no other database on the server is assumed to exist
    base = _TEST_DB.rsplit("/", 1)[0]
    name = f"{APP}_vector_test"
    with psycopg.connect(_TEST_DB, autocommit=True) as conn:
        if not conn.execute("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'").fetchone():
            pytest.skip("the pgvector extension is not available on this server")
        conn.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        conn.execute(f"CREATE DATABASE {name}")
    url = f"{base}/{name}"
    env = {**os.environ, "DATABASE_URL": url, "RELEVANCE_BACKEND": "pgvector",
           "EMBEDDINGS": "on", "PYTHONPATH": os.pathsep.join(["src", "."])}
    subprocess.run([sys.executable, "-m", "mayinsa.migrate", "--all"], env=env, check=True,
                   capture_output=True)
    yield env
    with psycopg.connect(_TEST_DB, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


@pytest.fixture()
def seen(vector_db):
    out = subprocess.run([sys.executable, str(_PROBE)], env=vector_db, check=True,
                         capture_output=True, text=True).stdout
    return json.loads(out.strip().splitlines()[-1])


def test_finding_by_meaning(seen):
    # A status filter holds for the hits by meaning.
    assert seen["open"] == [seen["expected_open"]]
    assert seen["done"] == seen["expected_done"]
    # Without the model: words alone, and what was saved then is worked on once it is there.
    assert seen["words_alone"] == [] and seen["gave_up"]
    assert seen["worked_on"] == [5, 0]
    # Another word for it finds it, in its own project only. What is about nothing here finds nothing.
    assert seen["stove"] == [seen["oven"]]
    assert seen["about_nothing_here"] == []
