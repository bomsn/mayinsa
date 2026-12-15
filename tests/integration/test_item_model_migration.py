"""0010: every row gets a stable item number, whichever build wrote it.

The backfill is exercised on a scratch database migrated to 0009 and seeded with
pre-v2 shapes (version chains, a forgotten row, a branched chain, a second project).
The triggers are exercised on the live test database, including the write pattern of
the previous build, which deploy.sh keeps serving while 0010 applies.
"""

from __future__ import annotations

import threading
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from psycopg import errors as pg_errors
from psycopg.rows import dict_row

from mayinsa import migrate
from mayinsa.config import get_settings
from mayinsa.core import service
from mayinsa.db import fetch_all, fetch_one, tx
from tests.scenarios.generators import ideas

pytestmark = pytest.mark.postgres_only  # Postgres schema migration 0010 and its triggers

_T0 = datetime(2026, 7, 1, tzinfo=UTC)


def _sql_files(upto: str | None = None) -> list[str]:
    """Schema SQL in apply order, without the optional pgvector step."""
    out = []
    for f in migrate._schema_files():
        if migrate._is_optional(f.name):
            continue
        if upto is not None and f.name[:4] > upto:
            break
        out.append(f.read_text(encoding="utf-8"))
    return out


@pytest.fixture()
def legacy_db(db):
    """A scratch database at schema level 0009 (pre-v2), dropped afterwards."""
    base = get_settings().database_url
    name = f"fg_mig_{uuid.uuid4().hex[:8]}_test"
    with psycopg.connect(base, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    parts = urlsplit(base)
    url = urlunsplit(parts._replace(path=f"/{name}"))
    conn = psycopg.connect(url, row_factory=dict_row, autocommit=True)
    try:
        for sql in _sql_files(upto="0009"):
            conn.execute(sql)
        yield conn
    finally:
        conn.close()
        with psycopg.connect(base, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _apply_0010(conn) -> None:
    sql = next(f.read_text(encoding="utf-8") for f in migrate._schema_files()
               if f.name.startswith("0010_"))
    with conn.transaction():
        conn.execute(sql)


def _project(conn, slug: str) -> str:
    return conn.execute("INSERT INTO fg_projects (slug) VALUES (%s) RETURNING id::text AS id",
                        (slug,)).fetchone()["id"]


def _type(conn, project_id: str, slug: str, policy: str, mode: str = "log") -> str:
    return conn.execute(
        "INSERT INTO fg_types (project_id, slug, surfacing_policy, merge_mode) "
        "VALUES (%s, %s, %s, %s) RETURNING id::text AS id",
        (project_id, slug, policy, mode)).fetchone()["id"]


def _row(conn, project_id: str, type_id: str, content: str, minutes: int, *,
         supersedes: str | None = None, live: bool = True) -> str:
    """A row exactly as the pre-v2 build wrote it (no v2 columns)."""
    at = _T0 + timedelta(minutes=minutes)
    rid = conn.execute(
        "INSERT INTO fg_memories (project_id, type_id, content, dedup_hash, recorded_at, "
        "valid_from, supersedes_id, expired_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
        "RETURNING id::text AS id",
        (project_id, type_id, content, uuid.uuid4().bytes, at, at, supersedes,
         None if live else at + timedelta(seconds=30))).fetchone()["id"]
    if supersedes:
        conn.execute("UPDATE fg_memories SET superseded_by_id = %s WHERE id = %s", (rid, supersedes))
    return rid


def _numbers(conn, ids: list[str]) -> list[int]:
    rows = conn.execute("SELECT id::text AS id, item_no FROM fg_memories WHERE id = ANY(%s::uuid[])",
                        (ids,)).fetchall()
    by_id = {r["id"]: r["item_no"] for r in rows}
    return [by_id[i] for i in ids]


def test_backfill_numbers_each_chain_once_in_order(legacy_db):
    c = legacy_db
    a = _project(c, "proj-a")
    b = _project(c, "proj-b")
    rule = _type(c, a, "voice", "always", "canonical")
    log = _type(c, a, "progress", "digest")
    note = _type(c, a, "research", "on_query")
    ptr = _type(c, a, "runbook", "reference", "canonical")
    b_note = _type(c, b, "notes", "on_query")

    # chain of three versions, begun first
    v1 = _row(c, a, rule, "Voice v1", 0, live=False)
    v2 = _row(c, a, rule, "Voice v2", 10, supersedes=v1, live=False)
    v3 = _row(c, a, rule, "Voice v3", 20, supersedes=v2)
    # a forgotten row: expired with no successor, still its own item
    gone = _row(c, a, log, "Shipped the thing", 1, live=False)
    # a branched chain: the earliest successor continues, the later one becomes new
    root = _row(c, a, note, "Finding v1", 2, live=False)
    early = _row(c, a, note, "Finding v2a", 5, supersedes=root)
    late = _row(c, a, note, "Finding v2b", 6, supersedes=root)
    pointer = _row(c, a, ptr, "See the deploy runbook", 3)
    other = _row(c, b, b_note, "Project B's first note", 0)

    _apply_0010(c)

    assert _numbers(c, [v1, v2, v3]) == [1, 1, 1]
    assert _numbers(c, [gone, root, pointer]) == [2, 3, 4]
    assert _numbers(c, [early, late]) == [3, 5]  # the later branch starts item 5
    assert _numbers(c, [other]) == [1]          # numbering is per project
    counters = {r["slug"]: r["next_item_no"] for r in
                c.execute("SELECT slug, next_item_no FROM fg_projects WHERE slug LIKE 'proj-%'")}
    assert counters == {"proj-a": 6, "proj-b": 2}

    kinds = {r["slug"]: r["kind"] for r in c.execute("SELECT slug, kind FROM fg_types WHERE project_id IN (%s, %s)", (a, b))}
    assert kinds == {"voice": "rule", "progress": "record", "research": "note",
                     "runbook": "pointer", "notes": "note"}
    status = {r["content"]: r["status"] for r in c.execute("SELECT content, status FROM fg_memories")}
    # every rule version is active, so the pinned set is unchanged; other kinds have none
    assert [status[x] for x in ("Voice v1", "Voice v2", "Voice v3")] == ["active"] * 3
    assert {status[x] for x in ("Shipped the thing", "Finding v1", "See the deploy runbook")} == {None}
    origins = {r["origin"] for r in c.execute("SELECT DISTINCT origin FROM fg_memories")}
    assert origins == {"import"}


def test_backfill_leaves_seeded_rows_and_counts_intact(legacy_db):
    c = legacy_db
    before = c.execute("SELECT id, content, metadata, expired_at FROM fg_memories ORDER BY id").fetchall()
    _apply_0010(c)
    after = c.execute("SELECT id, content, metadata, expired_at FROM fg_memories ORDER BY id").fetchall()
    assert after == before
    assert c.execute("SELECT count(*) AS n FROM fg_memories WHERE item_no IS NULL").fetchone()["n"] == 0


def test_cross_project_version_link_refuses_the_whole_migration(legacy_db):
    c = legacy_db
    a, b = _project(c, "proj-a"), _project(c, "proj-b")
    ta, tb = _type(c, a, "notes", "on_query"), _type(c, b, "notes", "on_query")
    first = _row(c, a, ta, "In A", 0, live=False)
    _row(c, b, tb, "In B, linked to A", 1, supersedes=first)
    with pytest.raises(pg_errors.RaiseException, match="cross projects"):
        _apply_0010(c)
    # rolled back as one unit: no v2 column was left behind
    assert c.execute("SELECT count(*) AS n FROM information_schema.columns "
                     "WHERE table_name = 'fg_memories' AND column_name = 'item_no'").fetchone()["n"] == 0


# ---- triggers, on the migrated test database ----------------------------------------

def _pid(slug: str) -> str:
    return fetch_one("SELECT id::text AS id FROM fg_projects WHERE slug = %s", (slug,))["id"]


def test_previous_build_write_pattern_rejoins_the_item(project):
    """The pre-v2 store expired the old row, inserted the new one unlinked, then linked
    it with an UPDATE. The new version must still continue the old item."""
    service.create_type(project, "notes", surfacing_policy="on_query", merge_mode="log")
    old = service.remember(project=project, niche=None, type="notes", content="Original wording.")
    pid = _pid(project)
    tid = fetch_one("SELECT type_id::text AS t FROM fg_memories WHERE id = %s", (old.id,))["t"]
    with tx() as cur:
        cur.execute("UPDATE fg_memories SET expired_at = now() WHERE id = %s", (old.id,))
        cur.execute("INSERT INTO fg_memories (project_id, type_id, content, dedup_hash) "
                    "VALUES (%s, %s, 'Edited wording.', %s) RETURNING id::text AS id",
                    (pid, tid, uuid.uuid4().bytes))
        new_id = cur.fetchone()["id"]
        cur.execute("UPDATE fg_memories SET supersedes_id = %s WHERE id = %s", (old.id, new_id))
    rows = fetch_all("SELECT item_no FROM fg_memories WHERE id = ANY(%s::uuid[])", ([old.id, new_id],))
    assert len({r["item_no"] for r in rows}) == 1


def test_versions_share_a_number_and_new_items_count_up(project):
    service.create_type(project, "voice", surfacing_policy="always", merge_mode="canonical",
                        subject_keys=["aspect"])
    first = service.remember(project=project, niche=None, type="voice", content="Tone is calm.",
                             metadata={"aspect": "tone"})
    revised = service.remember(project=project, niche=None, type="voice", content="Tone is warm.",
                               metadata={"aspect": "tone"})
    edited = service.update(revised.id, content="Tone is warm and direct.")
    other = service.remember(project=project, niche=None, type="voice", content="Pace is brisk.",
                             metadata={"aspect": "pace"})
    rows = {r["id"]: r for r in fetch_all(
        "SELECT id::text AS id, item_no, status, origin FROM fg_memories "
        "WHERE id = ANY(%s::uuid[])", ([first.id, revised.id, edited.id, other.id],))}
    assert rows[first.id]["item_no"] == rows[revised.id]["item_no"] == rows[edited.id]["item_no"]
    assert rows[other.id]["item_no"] == rows[first.id]["item_no"] + 1
    assert {r["status"] for r in rows.values()} == {"active"}  # rules default to in force
    nxt = fetch_one("SELECT next_item_no FROM fg_projects WHERE slug = %s", (project,))["next_item_no"]
    assert nxt == rows[other.id]["item_no"] + 1


def test_types_written_without_a_kind_get_one(project):
    expected = {"always": "rule", "digest": "record", "on_query": "note", "reference": "pointer"}
    for policy, kind in expected.items():
        slug = f"t-{policy.replace('_', '-')}"
        service.create_type(project, slug, surfacing_policy=policy, merge_mode="log")
        got = fetch_one("SELECT t.kind FROM fg_types t JOIN fg_projects p ON p.id = t.project_id "
                        "WHERE p.slug = %s AND t.slug = %s", (project, slug))["kind"]
        assert got == kind


def test_two_live_rows_can_never_share_a_number(project):
    service.create_type(project, "notes", surfacing_policy="on_query", merge_mode="log")
    a = service.remember(project=project, niche=None, type="notes", content="First live entry.")
    b = service.remember(project=project, niche=None, type="notes", content="Second live entry here.")
    taken = fetch_one("SELECT item_no FROM fg_memories WHERE id = %s", (a.id,))["item_no"]
    with pytest.raises(pg_errors.UniqueViolation), tx() as cur:
        cur.execute("UPDATE fg_memories SET item_no = %s WHERE id = %s", (taken, b.id))


def test_concurrent_new_items_get_distinct_consecutive_numbers(project):
    service.create_type(project, "notes", surfacing_policy="on_query", merge_mode="log")
    # distinct ideas (pairwise similarity <= 0.59), so none near-dup-merges into another
    texts = [i.text for i in ideas(12, seed=11)]
    errors: list[str] = []

    def write(text: str) -> None:
        try:
            service.remember(project=project, niche=None, type="notes", content=text)
        except Exception as e:  # noqa: BLE001
            errors.append(repr(e))

    threads = [threading.Thread(target=write, args=(t,)) for t in texts]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []
    nums = sorted(r["item_no"] for r in fetch_all(
        "SELECT m.item_no FROM fg_memories m JOIN fg_projects p ON p.id = m.project_id "
        "WHERE p.slug = %s", (project,)))
    assert nums == list(range(1, len(texts) + 1))
