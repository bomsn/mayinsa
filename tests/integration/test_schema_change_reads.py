"""A warm connection keeps reading after a migration adds a column.

With server-side prepared statements, a cached `SELECT *` plan fails with "cached plan
must not change result type" after ALTER TABLE ADD COLUMN, and the build still serving
during a deploy would error on every such read until restarted."""

from __future__ import annotations

import uuid

import pytest

from mayinsa.db import fetch_all, tx

pytestmark = pytest.mark.postgres_only  # a Postgres deploy window (old build, new schema)


def test_select_star_survives_an_added_column(db):
    table = f"fg_test_prep_{uuid.uuid4().hex[:8]}"
    with tx() as cur:
        cur.execute(f"CREATE TABLE {table} (n int)")
        cur.execute(f"INSERT INTO {table} VALUES (1)")
    try:
        for _ in range(8):  # past psycopg's default prepare threshold (5)
            assert fetch_all(f"SELECT * FROM {table}") == [{"n": 1}]
        with tx() as cur:
            cur.execute(f"ALTER TABLE {table} ADD COLUMN extra text")
        assert fetch_all(f"SELECT * FROM {table}") == [{"n": 1, "extra": None}]
    finally:
        with tx() as cur:
            cur.execute(f"DROP TABLE IF EXISTS {table}")
