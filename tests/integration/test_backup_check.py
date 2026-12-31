"""The two questions deploy/backup.sh asks of a database and of its restored copy, asked of
a real one: they must notice what a restore can lose without any row going missing."""

from __future__ import annotations

import re
from pathlib import Path

import psycopg
import pytest

from mayinsa.config import get_settings

pytestmark = pytest.mark.postgres_only

SCRIPT = (Path(__file__).resolve().parents[2] / "deploy" / "backup.sh").read_text(encoding="utf-8")


def _question(name: str) -> str:
    return re.search(rf'^{name}="\n(.*?)"$', SCRIPT, re.M | re.S).group(1)


def _shape(conn: psycopg.Connection) -> set[str]:
    return {row[0] for row in conn.execute(_question("SHAPE_SQL"))}


@pytest.mark.parametrize("damage", [
    "ALTER TABLE fg_memories DISABLE ROW LEVEL SECURITY",
    "ALTER TABLE fg_memories NO FORCE ROW LEVEL SECURITY",
    "REVOKE SELECT ON fg_memories FROM mayinsa_rls",
    "GRANT DELETE ON fg_users TO mayinsa_rls",
    "ALTER TABLE fg_projects ALTER COLUMN slug DROP NOT NULL",
    "DROP INDEX fg_item_live",
])
def test_every_kind_of_damage_changes_the_shape(db, damage):
    with psycopg.connect(get_settings().database_url) as conn:
        before = _shape(conn)
        assert _shape(conn) == before
        conn.execute(damage)
        assert _shape(conn) != before
        conn.rollback()


def test_a_missing_policy_or_trigger_changes_the_shape(db):
    with psycopg.connect(get_settings().database_url) as conn:
        before = _shape(conn)
        policy, table = conn.execute(
            "SELECT policyname, tablename FROM pg_policies WHERE schemaname = 'public' "
            "ORDER BY 1, 2 LIMIT 1").fetchone()
        conn.execute(f'DROP POLICY "{policy}" ON "{table}"')
        assert before - _shape(conn) and not _shape(conn) - before
        conn.rollback()
        trigger, table = conn.execute(
            "SELECT tgname, tgrelid::regclass::text FROM pg_trigger WHERE NOT tgisinternal "
            "ORDER BY 1, 2 LIMIT 1").fetchone()
        conn.execute(f'DROP TRIGGER "{trigger}" ON {table}')
        assert before - _shape(conn)
        conn.rollback()


def test_every_table_a_backup_holds_is_counted(db):
    with psycopg.connect(get_settings().database_url) as conn:
        conn.execute("CREATE UNLOGGED TABLE made_again AS SELECT 1 AS n")  # pg_dump leaves it out
        counted = dict(row[0].split() for row in conn.execute(_question("COUNT_SQL")))
        tables = {row[0] for row in conn.execute(
            "SELECT relname FROM pg_class WHERE relkind = 'r' AND relpersistence = 'p' "
            "AND relnamespace = 'public'::regnamespace")}
        assert set(counted) == tables and "made_again" not in counted
        assert counted["fg_migrations"] == str(
            conn.execute("SELECT count(*) FROM fg_migrations").fetchone()[0])
        conn.rollback()
