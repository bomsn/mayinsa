"""The post-deploy repair for rules that replaced each other through the old hidden key.

The data mirrors what production actually held on 2026-10-04: two chains of unrelated
keyless rules, each replacing the previous one; a row an agent later forgot; and facts
an agent had re-saved elsewhere under a proper key.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from mayinsa import post_deploy
from mayinsa.core import service
from mayinsa.db import fetch_all, fetch_one, tx
from mayinsa.migrations.post_deploy import m2026_10_05_unshare_keyless_rules as repair

pytestmark = pytest.mark.postgres_only  # a Postgres-era data step (SQLite's baseline starts repaired)

_T0 = datetime(2026, 7, 16, tzinfo=UTC)
_LEGACY = "__singleton__"

TOOL_ONLY = "u/devhandle mentions the product only as a tool it uses and never claims to build it."
PERSONA = "u/devhandle is a stealth practitioner who manages eight shops and writes casually."
READS_HUMAN = "Reddit posts must read like the account holder typed them: casual, first-person, imperfect."
BLOCKED = "u/devhandle is blocked by Reddit as of July 17; route its work to the founder account."
TERRITORY = "Video creative territory is loss aversion: AI is recommending your competitors."
OWN_DATA = "Exclude our own and seeded demo domains before publishing any pooled figure."
HERO = "Every figure in a post's hero image must match the body after any rewrite."
FILM = "Promo film concept is The Missing Note, a music box where the brand is the silent tine."
VOICE = "The mockumentary narration voice is locked to take seed 21 with a dry interviewer."


@pytest.fixture()
def legacy_rules(project):
    """Rows exactly as the old write path left them, plus cleanup of what the repair writes."""
    service.create_type(project, "hard-decisions", surfacing_policy="always",
                        merge_mode="canonical", subject_keys=["topic"])
    service.create_type(project, "brand-voice", surfacing_policy="always",
                        merge_mode="canonical", subject_keys=["aspect"])
    pid = fetch_one("SELECT id::text AS id FROM fg_projects WHERE slug = %s", (project,))["id"]
    tids = {r["slug"]: r["id"] for r in fetch_all(
        "SELECT slug, id::text AS id FROM fg_types WHERE project_id = %s", (pid,))}
    ids: dict[str, str] = {}

    def row(key, text, minutes, *, type_="hard-decisions", subject=_LEGACY, after=None,
            live=True):
        at = _T0 + timedelta(minutes=minutes)
        with tx() as cur:
            if after:  # the old store expired its predecessor, then linked the new row
                cur.execute("UPDATE fg_memories SET expired_at = %s WHERE id = %s", (at, ids[after]))
            cur.execute(
                "INSERT INTO fg_memories (project_id, type_id, content, dedup_hash, "
                "recorded_at, valid_from, supersedes_id, expired_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id::text AS id",
                (pid, tids[type_], text, uuid.uuid4().bytes, at, at,
                 ids.get(after) if after else None, None if live else at + timedelta(seconds=5)))
            ids[key] = cur.fetchone()["id"]
            # Set apart from the insert: these rows predate 0010, whose insert trigger
            # would strip the hidden key.
            cur.execute("UPDATE fg_memories SET subject = %s WHERE id = %s", (subject, ids[key]))
            if after:
                cur.execute("UPDATE fg_memories SET superseded_by_id = %s, valid_to = %s WHERE id = %s",
                            (ids[key], at, ids[after]))

    # chain 1: each unrelated rule replaced the one before; the last was later forgotten
    row("tool_only", TOOL_ONLY, 0)
    row("persona", PERSONA, 10, after="tool_only")
    row("reads_human", READS_HUMAN, 20, after="persona")
    row("blocked", BLOCKED, 30, after="reads_human")
    row("territory", TERRITORY, 40, after="blocked")
    row("own_data", OWN_DATA, 50, after="territory", live=False)
    # chain 2: the hero rule kept being re-saved, each time hiding something else
    row("hero_1", HERO, 60)
    row("film", FILM, 70, after="hero_1")
    row("hero_2", HERO, 80, after="film")
    row("voice", VOICE, 90, after="hero_2")
    row("hero_3", HERO, 100, after="voice")
    # facts an agent had re-saved under a proper key
    row("reads_human_keyed", READS_HUMAN, 21, type_="brand-voice", subject="reddit voice")
    row("film_keyed", FILM, 71, subject="promo film")
    row("voice_keyed", VOICE, 91, subject="mockumentary voice")

    yield pid, ids
    with tx() as cur:
        cur.execute("DELETE FROM fg_audit_log WHERE memory_id = ANY(%s::uuid[])", (list(ids.values()),))
        cur.execute("DELETE FROM fg_deploy_migrations WHERE id = %s", (repair.ID,))


def _state(ids: dict[str, str]) -> dict[str, dict]:
    rows = fetch_all("SELECT id::text AS id, item_no, expired_at IS NULL AS live, subject, "
                     "supersedes_id::text AS prev, superseded_by_id::text AS nxt "
                     "FROM fg_memories WHERE id = ANY(%s::uuid[])", (list(ids.values()),))
    by_id = {r["id"]: r for r in rows}
    return {k: by_id[v] for k, v in ids.items()}


def test_repair_restores_hidden_rules_and_links_resaved_ones(legacy_rules):
    pid, ids = legacy_rules
    before = _state(ids)
    assert not before["tool_only"]["live"] and before["hero_3"]["live"]

    report = post_deploy.run(release_sha="test", modules=[repair])
    assert report["ok"], report
    # 9 accidental replacements (5 in chain 1, 4 in chain 2), 11 legacy rows unkeyed
    assert report["results"][0]["detail"].startswith(
        "9 accidental replacements undone: 4 rules live again, 5 linked to their live copy; 11 rows unkeyed")
    s = _state(ids)

    # hidden facts with no live copy are live again
    assert [s[k]["live"] for k in ("tool_only", "persona", "blocked", "territory")] == [True] * 4
    # the forgotten row stays forgotten; re-saved facts stay in history
    assert [s[k]["live"] for k in ("own_data", "reads_human", "film", "voice", "hero_1", "hero_2")] == [False] * 6
    assert s["hero_3"]["live"]
    # no version link survives between unrelated rules, and nothing keeps the hidden key
    assert all(s[k]["prev"] is None and s[k]["nxt"] is None for k in s if not k.endswith("_keyed"))
    assert {r["subject"] for r in s.values()} == {None, "reddit voice", "promo film", "mockumentary voice"}
    # every row is its own item; live items never share a number
    numbers = [s[k]["item_no"] for k in s]
    assert len(set(numbers)) == len(numbers)
    # each re-saved fact points at the live copy, by its CURRENT number
    links = {(r["from_item"], r["to_item"]) for r in fetch_all(
        "SELECT from_item, to_item FROM fg_links WHERE project_id = %s AND kind = 'merged_into'", (pid,))}
    assert links == {
        (s["reads_human"]["item_no"], s["reads_human_keyed"]["item_no"]),
        (s["film"]["item_no"], s["film_keyed"]["item_no"]),
        (s["voice"]["item_no"], s["voice_keyed"]["item_no"]),
        (s["hero_1"]["item_no"], s["hero_3"]["item_no"]),
        (s["hero_2"]["item_no"], s["hero_3"]["item_no"]),
    }
    # every change is audited
    actions = {r["action"] for r in fetch_all(
        "SELECT action FROM fg_audit_log WHERE actor = 'system:post-deploy' AND memory_id = ANY(%s::uuid[])",
        (list(ids.values()),))}
    assert actions == {"unkey", "unlink", "restore", "link_live_copy"}

    again = post_deploy.run(release_sha="test", modules=[repair])
    assert again["results"][0]["status"] == post_deploy.ALREADY
    assert _state(ids) == s


def test_restored_rules_are_pinned_again(legacy_rules, project):
    post_deploy.run(release_sha="test", modules=[repair])
    pinned = {i.text for i in service.context(project).pinned}
    assert {TOOL_ONLY, PERSONA, BLOCKED, TERRITORY, HERO, READS_HUMAN, FILM, VOICE} <= pinned
    assert OWN_DATA not in pinned
    assert len([t for t in pinned if t == HERO]) == 1


def test_the_previous_build_s_replacement_during_deploy_is_undone(legacy_rules, project):
    """While 0010 applies, the previous build still serves: it can replace the live
    hidden-key rule once more (expire it, insert unlinked, then link). 0010's trigger
    stores that write without the hidden key, and the repair undoes the replacement."""
    pid, ids = legacy_rules
    tid = fetch_one("SELECT t.id::text AS id FROM fg_types t WHERE t.project_id = %s "
                    "AND t.slug = 'hard-decisions'", (pid,))["id"]
    late = "Launch week posts go out at 9am Eastern."
    with tx() as cur:  # the previous build's supersede, step by step
        cur.execute("UPDATE fg_memories SET expired_at = now() WHERE id = %s", (ids["hero_3"],))
        cur.execute("INSERT INTO fg_memories (project_id, type_id, subject, content, dedup_hash) "
                    "VALUES (%s, %s, '__singleton__', %s, %s) RETURNING id::text AS id, subject, origin",
                    (pid, tid, late, uuid.uuid4().bytes))
        new = cur.fetchone()
        cur.execute("UPDATE fg_memories SET valid_to = now(), superseded_by_id = %s WHERE id = %s",
                    (new["id"], ids["hero_3"]))
        cur.execute("UPDATE fg_memories SET supersedes_id = %s WHERE id = %s", (ids["hero_3"], new["id"]))
    ids["late"] = new["id"]
    assert new["subject"] is None and new["origin"] == "import"  # the trigger stripped the key

    report = post_deploy.run(release_sha="test", modules=[repair])
    assert report["ok"], report
    s = _state(ids)
    assert s["hero_3"]["live"] and s["late"]["live"]  # both facts are live again
    assert s["late"]["prev"] is None and s["hero_3"]["item_no"] != s["late"]["item_no"]
    pinned = {i.text for i in service.context(project).pinned}
    assert {HERO, late} <= pinned


def test_an_explicit_edit_through_the_previous_build_keeps_its_link(legacy_rules):
    """The previous build's update() kept the hidden key. Its signature (source 'api',
    same niche and external id, metadata kept) marks a deliberate edit, not an accident."""
    pid, ids = legacy_rules
    with tx() as cur:
        cur.execute("UPDATE fg_memories SET source = 'api' WHERE id = %s", (ids["persona"],))
    report = post_deploy.run(release_sha="test", modules=[repair])
    assert report["ok"], report
    s = _state(ids)
    assert s["persona"]["prev"] == ids["tool_only"]  # the edit stays a version
    assert not s["tool_only"]["live"] and s["persona"]["live"]
    assert s["tool_only"]["item_no"] == s["persona"]["item_no"]


def test_verify_holds_after_users_merge_and_forget(legacy_rules, project):
    """A repair retried on a later deploy must not fail on what users did since: merging
    an item and then forgetting the target legitimately leaves a link to a dead item."""
    import psycopg

    from mayinsa.config import get_settings
    from mayinsa.migrations.post_deploy import MigrationContext

    assert post_deploy.run(release_sha="test", modules=[repair])["ok"]
    service.create_type(project, "idea", kind="item")
    a = service.remember(project=project, niche=None, type="idea",
                         content="Run a weekly pricing teardown on Reddit.")
    b = service.remember(project=project, niche=None, type="idea",
                         content="Publish a monthly benchmark of AI answer citations.")
    service.update(a.item, project=project, merged_into=b.item)
    service.forget(b.item, project=project)
    with psycopg.connect(get_settings().database_url) as conn:
        from psycopg.rows import dict_row
        conn.row_factory = dict_row
        repair.verify(MigrationContext(connection=conn, release_sha="test"))
