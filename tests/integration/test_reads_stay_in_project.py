"""A read costs what its own project holds, however many accounts share the server.

Each statement behind the everyday reads is planned by Postgres itself. With sequential
scans priced out, one that still walks fg_memories without an index condition is one no
index can serve: it reads every account's memories to answer for one.

Which plan Postgres picks depends on what it last measured, so a statement that leaves its
project out may look fine on one day. Each is therefore also held to naming it.
"""

from __future__ import annotations

import re

import pytest

from mayinsa.core import service
from mayinsa.db import _counting_cursor
from tests.sql import tx

pytestmark = pytest.mark.postgres_only


@pytest.fixture()
def busy_neighbours(project):
    """Other projects with far more memories: on a table of a few rows every plan costs the
    same, and Postgres may choose any of them. Several, because when one project holds every
    row, Postgres expects any other to be as large and reads everything."""
    slugs = [f"{project}-neighbour-{n}" for n in range(10)]
    for slug in slugs:
        service.create_project(slug)
    with tx() as cur:
        # In areas, as real ones are: an index on the area holds only the rows that have one.
        cur.execute("INSERT INTO fg_niches (project_id, slug) "
                    "SELECT id, 'area-' || a FROM fg_projects, generate_series(0, 4) AS a "
                    "WHERE slug::text = ANY(%s)", (slugs,))
        cur.execute(
            """
            INSERT INTO fg_memories (project_id, type_id, niche_id, content, dedup_hash)
            SELECT t.project_id, t.id, a.id, 'Neighbour note ' || n,
                   sha256(convert_to(p.slug || '-' || n, 'UTF8'))
            FROM fg_types t JOIN fg_projects p ON p.id = t.project_id
                 CROSS JOIN generate_series(1, 100) AS n
                 JOIN fg_niches a ON a.project_id = p.id AND a.slug = 'area-' || n %% 5
            WHERE p.slug::text = ANY(%s) AND t.slug = 'decision'
            """,
            (slugs,),
        )
        # Of every table these reads join: what was measured last depends on the tests before.
        cur.execute("ANALYZE fg_projects, fg_types, fg_niches, fg_memories")
    yield
    with tx() as cur:
        cur.execute("DELETE FROM fg_projects WHERE slug::text = ANY(%s)", (slugs,))


def _first_columns() -> dict[str, str]:
    """What each index on fg_memories is sorted by first."""
    with tx() as cur:
        cur.execute("SELECT indexrelid::regclass::text AS name, "
                    "pg_get_indexdef(indexrelid, 1, true) AS first "
                    "FROM pg_index WHERE indrelid = 'fg_memories'::regclass")
        return {row["name"]: row["first"] for row in cur.fetchall()}


def _walks(node: dict, first: dict[str, str]) -> list[str]:
    """The nodes of a plan that read fg_memories, or one of its indexes, from end to end.

    A condition on a later column of an index alone still reads all of it. A bitmap heap
    scan reads what the index scans below it found, and those are checked on their own."""
    found = []
    index = node.get("Index Name")
    if index in first:
        if first[index] not in node.get("Index Cond", ""):
            found.append(f"{node['Node Type']} on {index}")
    elif node.get("Relation Name") == "fg_memories" and node["Node Type"] != "Bitmap Heap Scan":
        found.append(f"{node['Node Type']} on the table")
    for child in node.get("Plans", ()):
        found += _walks(child, first)
    return found


def _unbound(sql: str) -> list[str]:
    """The names under which a statement reads fg_memories without saying whose: neither the
    project nor the very versions it wants."""
    names = re.findall(r"\bfg_memories\s+(\w+)", sql)
    assert names, f"give fg_memories a short name here, so this can be checked: {sql}"
    return [n for n in names
            if not re.search(rf"\b{n}\.project_id = |= {n}\.project_id\b|\b{n}\.id = ANY\(", sql)]


def test_no_everyday_read_walks_every_accounts_memories(db, project, busy_neighbours, monkeypatch):
    service.create_project(project)
    service.create_niche(project, "backend")
    service.create_niche(project, "backend/api")
    for i in range(3):
        service.remember(project=project, type="decision", niche="backend",
                         metadata={"topic": f"release {i}"},
                         content=f"Release {i} goes out on a weekday morning.")

    planned, walks, unbound, first = 0, [], [], _first_columns()
    assert first

    cursor = _counting_cursor()
    real, explaining = cursor.execute, False

    def checked(cur, sql, params=None, **kwargs):
        nonlocal planned, explaining
        if not explaining and "fg_memories" in sql and sql.split()[0] in ("SELECT", "WITH"):
            explaining = True
            try:
                real(cur, "SET enable_seqscan = off")
                # A merge join may read a whole index only for its order, which on a table
                # this small costs the same as looking up the rows it wants.
                real(cur, "SET enable_mergejoin = off")
                real(cur, "EXPLAIN (FORMAT JSON) " + sql, params)
                (plan,) = cur.fetchone().values()
            finally:
                real(cur, "RESET enable_seqscan")
                real(cur, "RESET enable_mergejoin")
                explaining = False
            planned += 1
            if _unbound(sql):
                unbound.append(" ".join(sql.split())[:160])
            bad = _walks(plan[0]["Plan"], first)
            if bad:
                walks.append(f"{bad}: {' '.join(sql.split())[:160]}")
        return real(cur, sql, params, **kwargs)

    monkeypatch.setattr(cursor, "execute", checked)

    service.context(project, hint="weekday release")
    service.context(project, niche="backend", hint="weekday release")
    service.search(project, "weekday release")
    service.list_items(project)
    service.list_types(project)
    service.list_niches(project)
    service.list_projects()

    assert planned > 20, "the reads were not planned, so nothing was checked"
    assert not unbound, "reads that never say whose memories they want:\n" + "\n".join(unbound)
    assert not walks, "\n".join(walks)
