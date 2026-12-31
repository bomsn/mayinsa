"""Export and import (core/transfer.py), on both stores and between them.

An import must recreate a project exactly: the same reads, byte for byte, from the
store it lands in (the pack, every list page, get with history, search, the catalog),
and an export of it must be the file that was imported. What was withdrawn stays
withdrawn, numbers are never reused, a project that holds memories is never mixed with
another history, and an import is all or nothing.

The source is a store of each kind made for this module (Postgres: a database of its
own, both migration stages run, as a deployed server's; SQLite: a file the same way),
so the file's data steps are those a real store records. Targets are fresh stores of
each kind.
"""

from __future__ import annotations

import json
import re
import tempfile
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit, urlunsplit

import pytest

from mayinsa import post_deploy
from mayinsa.core import render, service, transfer, transfer_out
from mayinsa.core.errors import InvalidInput, NotFound
from mayinsa.migrate import apply_migrations
from tests.conftest import _TEST_DB, _activate, _ensure_database
from tests.ledger import post
from tests.sql import fetch_all, fetch_one

_STORES = ("postgres", "sqlite")
# The local commands' data folders, one per store (removed when the session ends).
_DATA_ROOT = tempfile.TemporaryDirectory(prefix="transfer-cli-")
_DATA_DIRS: dict[str, Path] = {}


def _postgres_url(name: str) -> str:
    return urlunsplit(urlsplit(_TEST_DB)._replace(path=f"/{name}"))


def _fresh(kind: str, where: Path, name: str) -> str:
    """A new store of ``kind``, migrated and with its data steps settled, active."""
    if kind == "sqlite":
        url = "sqlite:///" + (where / f"{name}.db").as_posix()
    else:
        import psycopg

        # named after the run's own database: another run may be using the same server
        database = f"{urlsplit(_TEST_DB).path[1:].removesuffix('_test')}_{name}_test"
        url = _postgres_url(database)
        try:
            _ensure_database(_TEST_DB)
        except Exception as e:  # noqa: BLE001 - as the db fixture: no server, no test
            pytest.skip(f"no test Postgres reachable ({e})")
        _activate(_TEST_DB)  # no connection of ours may hold the database being dropped
        admin = urlunsplit(urlsplit(_TEST_DB)._replace(path="/postgres"))
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(f"DROP DATABASE IF EXISTS {database} WITH (FORCE)")
            conn.execute(f"CREATE DATABASE {database}")
    _activate(url)
    apply_migrations(include_optional=False)
    assert post_deploy.run()["error"] is None
    return url


@pytest.fixture(scope="module", params=_STORES)
def store_url(request, tmp_path_factory):
    yield _fresh(request.param, tmp_path_factory.mktemp("transfer"), "transfer_source")


@pytest.fixture()
def source(store_url):
    """The module's source store, active for the test."""
    _activate(store_url)
    yield store_url
    _activate(store_url)


@pytest.fixture(params=_STORES)
def target_kind(request):
    return request.param


def _slug() -> str:
    return f"xfer-{uuid.uuid4().hex[:8]}"


def _save(p: str, **kw):
    r = service.remember(project=p, niche=kw.pop("niche", None), **kw)
    assert r.status.value in ("stored", "updated"), r.reason
    return r


def _session(p: str) -> dict[str, str]:
    """Writes where a copy could go wrong: hyphens and slashes in slugs, nested metadata
    with keys of different lengths, numbers, a body, a proposal, a merge (and the
    similar-items link before it), status changes, a new version, a forget and a
    purge. Returns the items' references by role."""
    service.create_project(p, title="Transfer")
    for niche in ("gtm/x", "gtma", "gtm-a"):
        service.create_niche(p, niche)
    service.create_type(p, "brand-x", kind="rule", subject_keys=["aspect"], priority=90,
                        description="House rules for X.")
    decision = _save(p, type="decision", content="Use SQLite for the local store.",
                     metadata={"topic": "storage", "zz": 1, "a": [1, {"bb": 2, "a": 1.5}]},
                     body="Zero setup; one file.\nWAL keeps readers going.",
                     check_on="2099-01-01", said="sqlite. one file, no fuss")
    _save(p, type="brand-x", niche="gtm/x", content="On X, lead with the number.",
          metadata={"aspect": "x lead"})
    _save(p, type="decision", niche="gtm-a", content="Publish the benchmark before the launch.",
          metadata={"topic": "benchmark"}, origin="agent")
    ideas = [_save(p, type="idea", content=text, fields=fields) for text, fields in (
        ("Ship a stdio MCP entrypoint for local mode.", {"impact": 4, "effort": 2, "confidence": 3}),
        ("Export every item as Markdown for review in PRs.", {"impact": 3, "effort": 3, "confidence": 4}),
        ("Ship a stdio MCP entry point for the local mode.", {}),
        ("Add a doctor command that warns on synced folders.", {"impact": 2, "effort": 1, "confidence": 5}),
        ("Count tokens on the rendered pack, not the JSON.", {}),
    )]
    for i in range(3):
        _save(p, type="progress", content=f"Opened shop {i}: it sold out on {i + 1} day(s).")
    _save(p, type="research", niche="gtm/x", content="Threads with a figure in the first line get more replies.",
          body="Sampled 40 threads.")
    _save(p, type="failed-idea", content="Do not deliver bread by bicycle in winter.",
          metadata={"approach": "bicycle delivery"}, body="It arrived cold.")
    service.update(ideas[2].item, project=p, merged_into=ideas[0].item)
    service.update(ideas[1].item, project=p, status="done")
    service.update(ideas[3].item, project=p, body="Check OneDrive, Dropbox and WSL drvfs paths.")
    service.update(decision.item, project=p, content="Use SQLite for the local store, WAL mode.")
    service.forget(ideas[4].item, project=p)
    gone = _save(p, type="idea", content="A note saved by mistake about the hunter-zebra rota.")
    service.forget(gone.item, project=p, force=True)
    return {"decision": decision.item, "kept": ideas[0].item, "merged": ideas[2].item,
            "done": ideas[1].item, "doctor": ideas[3].item, "forgotten": ideas[4].item,
            "purged": gone.item}


_CURSOR = re.compile(r'cursor="[^"]*"|"(?:next_cursor|history_cursor)": "[^"]*"')


def _pages(read, **kw) -> list[str]:
    out, cursor = [], None
    for _ in range(50):
        page = read(cursor=cursor, **kw)
        out.append(render.page(page))
        cursor = page.next_cursor
        if not cursor:
            return out
    pytest.fail("a listing that never ends")


def _reads(p: str) -> dict[str, str]:
    """Every read an agent or a person makes of the project, rendered. Only cursors are
    masked: they carry their listing's start time, so no two runs share one."""
    every = [f"#{n}" for n in range(1, 25)]
    out = {
        "pack": render.context(service.context(p)),
        "pack gtm/x": render.context(service.context(p, niche="gtm/x")),
        "pack rules only": render.context(service.context(p, budget_tokens=0)),
        "pack hint": render.context(service.context(p, hint="local store for the stdio mode")),
        "search": render.search(service.search(p, "ship local mode store")),
        "search history": render.search(service.search(p, "SQLite store", include_superseded=True)),
        "search body": repr(service.search(p, "OneDrive drvfs").model_dump(mode="json")),
        "search purged": render.search(service.search(p, "hunter-zebra rota", include_superseded=True)),
        "get": render.get(service.get_items(every, project=p, history=True)),
        "get json": json.dumps(service.get_items(every, project=p, history=True)
                               .model_dump(mode="json")),
        "types": repr(service.list_types(p)),
        "niches": repr(service.list_niches(p)),
    }
    for label, kw in (("list", {}), ("list all", {"status": "all"}),
                      ("list oldest", {"sort": "oldest", "status": "all"}),
                      ("list touched", {"sort": "touched"}), ("list roi", {"sort": "roi"}),
                      ("list by type", {"group_by": "type", "status": "all"}),
                      ("list gtm", {"niche": "gtm", "status": "all"})):
        out[label] = "\n".join(_pages(service.list_items, project=p, budget=500, **kw))
    return {k: _CURSOR.sub("<cursor>", v) for k, v in out.items()}


def _import(lines, **kw):
    return transfer.import_(iter(lines), actor="local", **kw)


def _past_the_newest(lines: list[str]) -> None:
    """Wait until the active store's clock is past every time in the file. Stores keep
    their own clocks (this host's Postgres container runs 0.5-1.5 s ahead of it, and a
    fresh container's drifts), and a listing puts an item touched at or after its start
    last, marked changed: rows saved moments before an export are 'newer' than a slower
    target's clock until it passes them. Called before an import, it also keeps the
    import from reading the file as one from a store whose clock runs ahead (a project's
    updated_at is then lowered to the target's clock, and the versions are reported
    ahead), which only the tests of that case want."""
    import time

    from mayinsa.store import get_store

    newest = max(value for line in lines for key, value in json.loads(line).items()
                 if key.endswith("_at") and key != "due_at"  # a day somebody chose
                 and isinstance(value, str))
    for _ in range(100):
        with get_store().read() as tx:
            if transfer_out.time_text(tx.now()) > newest:
                return
        time.sleep(0.1)
    pytest.fail(f"the store's clock never passed {newest}")


# --------------------------------------------------------------------------- round trips


def test_a_project_reads_back_byte_for_byte_from_a_fresh_store(source, target_kind, tmp_path):
    p = _slug()
    _session(p)
    before = _reads(p)
    exported = transfer.export([p])
    _fresh(target_kind, tmp_path, "transfer_target")
    _past_the_newest(exported.lines)
    report = _import(exported.lines)
    assert [(r.slug, r.action) for r in report.projects] == [(p, "created")]
    after = _reads(p)
    for read in before:
        assert after[read] == before[read], read
    # and an export of the import is the file that was imported
    assert transfer.export([p]).lines == exported.lines


def test_a_whole_store_moves_and_back(source, tmp_path):
    """Every project, global included, to a store of the other kind and back: every row
    comes back as it was, ids included, even in the projects every store starts with
    (global), which the import fills; such a
    project records when it was filled (its updated_at), and nothing else differs."""
    p = _slug()
    _session(p)
    there = "sqlite" if source.startswith("postgresql") else "postgres"
    first = transfer.export()
    before = _reads(p)
    _fresh(there, tmp_path, "transfer_there")
    assert {r.action for r in _import(first.lines).projects} >= {"created", "filled"}
    moved = transfer.export(first.projects).lines
    _fresh("postgres" if there == "sqlite" else "sqlite", tmp_path, "transfer_back")
    _import(moved)
    back = transfer.export(first.projects)
    assert len(back.lines) == len(first.lines)
    for a, b in zip(first.lines, back.lines):
        if a != b:
            ra, rb = json.loads(a), json.loads(b)
            assert ra["record"] == "project", (a, b)
            assert {k for k in ra if ra[k] != rb[k]} == {"updated_at"}, (a, b)
    _past_the_newest(first.lines)
    assert _reads(p) == before


# --------------------------------------------------------------------------- withdrawal


def test_what_was_withdrawn_stays_withdrawn(source, target_kind, tmp_path):
    p = _slug()
    refs = _session(p)
    next_no = fetch_one("SELECT next_item_no FROM fg_projects WHERE slug = %s", (p,))["next_item_no"]
    exported = transfer.export([p])
    # a hard-deleted item has no rows: no line of the file holds its text or its number
    assert not [line for line in exported.lines if "hunter-zebra" in line]
    assert not [line for line in exported.lines if f'"item_no":{refs["purged"][1:]},' in line]
    _fresh(target_kind, tmp_path, "transfer_target")
    _import(exported.lines)

    got = service.get_items([refs["forgotten"], refs["purged"], refs["merged"]], project=p)
    errors = {e["ref"]: e["error"] for e in got.errors}
    assert "forgotten" in errors[refs["forgotten"]]  # it came back, forgotten
    assert "no item" in errors[refs["purged"]]  # never there
    assert got.items[0].item == refs["kept"] and got.items[0].followed_to  # merged: followed
    assert not service.search(p, "rendered pack JSON", include_superseded=True).entries
    # the purged item's number is not handed out again
    assert _save(p, type="idea", content="Measure the import on twenty thousand items.").item \
        == f"#{next_no}"
    # forgetting the merge target here withdraws the merged wording too
    assert any("entry point" in e.summary for e in
               service.search(p, "stdio entry point", include_superseded=True).entries)
    service.forget(refs["kept"], project=p)
    assert not service.search(p, "stdio entry point", include_superseded=True).entries


# --------------------------------------------------------------------------- conflicts


def test_a_project_holding_memories_is_refused_and_nothing_is_written(source, tmp_path):
    a, b, other = _slug(), _slug(), _slug()
    for s in (a, b):
        service.create_project(s)
        _save(s, type="idea", content=f"Index the {s} export by item number for restores.")
    service.create_project(other)  # never written to: a store holding it may be filled
    lines = transfer.export([a, b, other]).lines
    # a restore meets every such project at once: the refusal names them all, and how
    # to take the others alone
    first, second = sorted((a, b))  # the file's order: by slug
    with pytest.raises(InvalidInput, match=f"projects '{first}', '{second}' already hold "
                                           f"something here .*import the others alone "
                                           f"\\(--project {other}\\)"):
        _import(lines)
    # all or nothing: in a store holding only b, a is not created either
    _fresh("sqlite" if source.startswith("sqlite") else "postgres", tmp_path, "transfer_target")
    service.create_project(b)
    _save(b, type="idea", content="Sign export files so an edited one is caught.")
    before = fetch_one("SELECT count(*) AS n FROM fg_memories")["n"]
    with pytest.raises(InvalidInput, match=f"project '{b}' already holds something here"):
        _import(lines)
    assert fetch_one("SELECT count(*) AS n FROM fg_memories")["n"] == before
    assert a not in {x["slug"] for x in service.list_projects()}


def test_a_project_that_handed_out_numbers_is_not_empty(source, tmp_path):
    """Purged to nothing, a project still handed out its numbers: an agent may hold its
    #1 yet. Filling it would make the file's #1 answer to that; only --replace may."""
    p = _slug()
    service.create_project(p)
    _save(p, type="idea", content="Keep a restore runbook beside the backups.")
    lines = transfer.export([p]).lines
    _fresh("sqlite", tmp_path, "transfer_target")
    service.create_project(p)
    _save(p, type="idea", content="A different first item, purged later.")
    service.forget("#1", project=p, force=True)
    assert "no item" in service.get_items(["#1"], project=p).errors[0]["error"]
    with pytest.raises(InvalidInput, match=f"project '{p}' already holds something "
                                           "here \\(or did: numbers were handed out\\)"):
        _import(lines)
    report = _import(lines, replace=True)
    assert [(r.action, r.purged_items) for r in report.projects] == [("replaced", 0)]
    assert _save(p, type="idea", content="Number the next item past both.").item == "#2"


def _with_more(lines: list[str], p: str) -> list[str]:
    """The file as a store with an extension writes it: a field of the project's and two records
    of a kind this installation has never heard of."""
    header, project, *rest, end = map(json.loads, lines)
    more = [{"record": "recipe", "project": p, "text": f"Bake {n} loaves."} for n in range(2)]
    return [json.dumps(r) for r in (header, project | {"next_recipe_no": 3}, *rest, *more,
                                    end | {"recipe": 2})]


def test_what_has_no_place_here_is_never_dropped_in_silence(source, tmp_path):
    p = _slug()
    _session(p)
    lines = transfer.export([p]).lines
    file = _with_more(lines, p)
    _fresh("sqlite", tmp_path, "no_place")
    with pytest.raises(InvalidInput, match=r"no place for \(1 project field next_recipe_no, "
                                           r"2 recipe\); nothing was imported\. .*\(--leave-out\)"):
        _import(file)
    assert p not in {x["slug"] for x in service.list_projects()}
    report = _import(file, leave_out=True)
    assert report.left_out == "1 project field next_recipe_no, 2 recipe"
    assert transfer.export([p]).lines == lines  # everything else came, as it was


def test_the_command_says_what_it_left_out(source, tmp_path):
    p = _slug()
    service.create_project(p)
    file = tmp_path / "more.jsonl"
    file.write_text("\n".join(_with_more(transfer.export([p]).lines, p)) + "\n", encoding="utf-8")
    url = _fresh("sqlite", tmp_path, "no_place_cli")
    refused = _cli("import", str(file), url=url, ok=False)
    assert refused.exit_code == 1 and "--leave-out" in refused.output
    assert "has no place for it: 1 project field next_recipe_no, 2 recipe" in _cli(
        "import", str(file), "--leave-out", url=url).output


def test_a_record_of_no_project_is_refused_whatever_it_is_called(source):
    p = _slug()
    service.create_project(p)
    file = _with_more(transfer.export([p]).lines, "nowhere")
    with pytest.raises(InvalidInput, match="unknown record 'recipe'"):
        transfer.parse(iter(file), leave_out=True)


def test_a_listing_across_a_restore_of_its_project_is_refused_in_words(source):
    """A restore brings items back with the file's (older) times, so a listing that
    began before it would read them as untouched since and could serve them nowhere:
    its cursors are refused, and a new listing serves everything."""
    from tests.scenarios.generators import notes

    p = _slug()
    service.create_project(p)
    for text in notes(30, seed=91, words=40):
        _save(p, type="idea", content=text)
    lines = transfer.export([p]).lines
    listed, ranked = service.list_items(p, budget=500), service.rank(p, budget=500)
    assert listed.next_cursor and ranked.next_cursor
    _import(lines, replace=True)  # the project restored over itself, ids and all
    for call in (lambda: service.list_items(p, budget=500, cursor=listed.next_cursor),
                 lambda: service.rank(p, budget=500, cursor=ranked.next_cursor)):
        with pytest.raises(InvalidInput, match=f"project '{p}' was restored from an export "
                                               "since this listing began"):
            call()
    page, seen = service.list_items(p, budget=500), []
    for _ in range(50):
        seen += [e.item_no for e in page.entries]
        if not page.next_cursor:
            break
        page = service.list_items(p, budget=500, cursor=page.next_cursor)
    assert sorted(seen) == list(range(1, 31))


@pytest.mark.postgres_only
def test_a_listing_after_an_import_pages_while_another_transaction_is_open(source, tmp_path):
    """A listing's start is the oldest open transaction of the service (a backup, an
    export hold one for long): a project filled by an import before the listing's first
    page must still page, whatever else is open."""
    import psycopg

    from tests.scenarios.generators import notes

    p = _slug()
    service.create_project(p)
    for text in notes(30, seed=92, words=40):
        _save(p, type="idea", content=text)
    lines = transfer.export([p]).lines
    target = _fresh("postgres", tmp_path, "transfer_target")
    service.create_project(p)  # holding nothing: the import fills it
    with psycopg.connect(target) as other:
        other.execute("SELECT 1")  # a transaction left open, as a long export's is
        _import(lines)
        page, seen = service.list_items(p, budget=500), []
        for _ in range(50):
            seen += [e.item_no for e in page.entries]
            if not page.next_cursor:
                break
            page = service.list_items(p, budget=500, cursor=page.next_cursor)
    assert sorted(seen) == list(range(1, 31))


def test_an_import_says_which_versions_are_dated_after_this_stores_clock(source, tmp_path):
    """A file from a store whose clock runs ahead holds times this store hasn't reached:
    listings show such versions as changed until it does, which the report says."""
    from datetime import UTC, datetime, timedelta

    from mayinsa.interfaces.cli import _import_text

    p = _slug()
    service.create_project(p)
    for text in ("Keep the clocks of both stores in sync.", "Check NTP on the server."):
        _save(p, type="idea", content=text)
    later = (datetime.now(UTC) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    exported = transfer.export([p]).lines
    shifted = []
    for line in exported:
        record = json.loads(line)
        if record["record"] == "version" and record["item_no"] == 2:
            record["recorded_at"] = later
        shifted.append(transfer.dumps(record))
    _fresh("sqlite", tmp_path, "transfer_target")
    _past_the_newest(exported)  # only the shifted version is ahead, whatever the source's clock
    dry = _import(shifted, dry_run=True)
    said = _import_text(dry)
    assert "1 version(s) are dated up to" in said and "after this store's clock" in said
    for report in (dry, _import(shifted)):
        (r,) = report.projects
        assert r.ahead == 1 and 3000 < r.ahead_seconds <= 3600, (r.ahead, r.ahead_seconds)


def test_replace_is_a_hard_delete_and_obeys_its_switch(source, monkeypatch):
    from mayinsa.config import get_settings

    p = _slug()
    service.create_project(p)
    _save(p, type="idea", content="Purge a project only with hard delete allowed.")
    lines = transfer.export([p]).lines
    monkeypatch.setenv("ALLOW_HARD_DELETE", "false")
    get_settings.cache_clear()
    try:
        for dry_run in (True, False):
            with pytest.raises(InvalidInput, match=f"--replace would hard-delete what '{p}' "
                                                   "hold, and hard delete is turned off"):
                _import(lines, replace=True, dry_run=dry_run)
        assert service.list_items(p).total == 1
    finally:
        monkeypatch.delenv("ALLOW_HARD_DELETE")
        get_settings.cache_clear()


def test_replace_purges_what_the_project_held_first(source):
    p = _slug()
    service.create_project(p)
    old = [_save(p, type="idea", content=t) for t in (
        "Mirror the store to a second disk every night.",
        "Mirror the store to a second disk each night, compressed.",
        "Keep a weekly offsite copy of the memory file.")]
    service.update(old[1].item, project=p, merged_into=old[0].item)
    lines = transfer.export([p]).lines
    newer = _save(p, type="idea", content="Encrypt the backups with the quokka cipher.")
    old_ids = [r["id"] for r in fetch_all(
        "SELECT m.id FROM fg_memories m JOIN fg_projects p ON p.id = m.project_id "
        "WHERE p.slug = %s", (p,))]

    dry = _import(lines, replace=True, dry_run=True)
    assert [(r.action, r.purged_items) for r in dry.projects] == [("replaced", 4)]
    assert service.get_items([newer.item], project=p).items  # the dry run purged nothing
    report = _import(lines, replace=True)
    assert [(r.action, r.purged_items) for r in report.projects] == [("replaced", 4)]
    # what it held is gone (the item written after the export with it), each version
    # audited as a hard delete; the file's items are back with their numbers
    assert not service.search(p, "quokka cipher", include_superseded=True).entries
    audited = fetch_all("SELECT memory_id FROM fg_audit_log WHERE action = 'delete' "
                        "AND detail->>'reason' = 'import_replace' AND memory_id = ANY(%s)",
                        (old_ids,))
    assert sorted(r["memory_id"] for r in audited) == sorted(old_ids)
    assert service.get_items([old[1].item], project=p).items[0].item == old[0].item
    assert [e.item for e in service.list_items(p).entries] == [old[2].item, old[0].item]
    # the number the purged item had is not reused
    assert _save(p, type="idea", content="Rotate the backup key yearly.").item == \
        f"#{int(newer.item[1:]) + 1}"


def test_an_empty_project_takes_the_exports_definitions(source, tmp_path):
    p = _slug()
    service.create_project(p)
    service.create_type(p, "brand-x", kind="rule", subject_keys=["aspect"],
                        description="House rules for X.")
    _save(p, type="brand-x", content="On X, lead with the number.", metadata={"aspect": "lead"})
    entry = dict(project=p, date="2026-10-17", platform="reddit", claim="exports are whole")
    logged = post(**entry, outcome="posted")
    lines = transfer.export([p]).lines
    _fresh("sqlite", tmp_path, "transfer_target")
    service.create_project(p, preset="gtm")  # other types, and one the file doesn't have
    service.create_type(p, "brand-x", kind="note", description="Something else entirely.")
    own_voice = fetch_one("SELECT t.id FROM fg_types t JOIN fg_projects x ON x.id = t.project_id "
                          "WHERE x.slug = %s AND t.slug = 'brand-voice'", (p,))["id"]

    report = _import(lines)
    (r,) = report.projects
    assert r.action == "filled" and "type brand-voice" in r.kept
    # the file's ids (an export of the import is the file), the target's extras kept as they were
    file_ids = {(json.loads(x)["record"], json.loads(x).get("slug")): json.loads(x)["id"]
                for x in lines if json.loads(x)["record"] in ("project", "type", "niche")}
    assert fetch_one("SELECT id FROM fg_projects WHERE slug = %s", (p,))["id"] == \
        file_ids[("project", p)]
    types = {t["slug"]: t for t in service.list_types(p)}
    assert types["brand-x"]["description"] == "House rules for X."  # the file's definition
    assert fetch_one("SELECT t.id FROM fg_types t JOIN fg_projects x ON x.id = t.project_id "
                     "WHERE x.slug = %s AND t.slug = 'brand-x'", (p,))["id"] == \
        file_ids[("type", "brand-x")]
    assert "brand-voice" in types  # the store's own, kept with its id
    assert fetch_one("SELECT t.id FROM fg_types t JOIN fg_projects x ON x.id = t.project_id "
                     "WHERE x.slug = %s AND t.slug = 'brand-voice'", (p,))["id"] == own_voice
    assert "On X, lead with the number." in render.context(service.context(p))
    # the dedup hash is this store's (its project and type ids): the same ledger key
    # finds the imported entry (a key match, which text similarity can't stand in for)
    again = post(**entry, outcome="posted; three replies by noon")
    assert (again.status.value, again.item) == ("updated", logged.item)


def test_a_dry_run_checks_everything_and_writes_nothing(source, tmp_path):
    p = _slug()
    _session(p)
    lines = transfer.export([p]).lines
    _fresh("sqlite", tmp_path, "transfer_target")
    dry = _import(lines, dry_run=True)
    assert dry.dry_run and [(r.slug, r.action) for r in dry.projects] == [(p, "created")]
    assert p not in {x["slug"] for x in service.list_projects()}
    assert fetch_one("SELECT count(*) AS n FROM fg_memories")["n"] == 0
    real = _import(lines)
    assert [(r.slug, r.action, r.items, r.versions) for r in real.projects] == \
        [(r.slug, r.action, r.items, r.versions) for r in dry.projects]
    with pytest.raises(InvalidInput, match="already holds something here"):
        _import(lines, dry_run=True)  # a dry run refuses what the import would


def test_ids_the_store_already_holds_are_refused(source):
    p = _slug()
    service.create_project(p)
    _save(p, type="idea", content="Keep export files out of the repository.")
    lines = transfer.export([p]).lines
    # the same file under another name: its project id is this store's
    renamed = [line.replace(f'"{p}"', '"xfer-renamed"') for line in lines]
    with pytest.raises(InvalidInput, match="already has a project with the id of "
                                           "'xfer-renamed''s project 'xfer-renamed'"):
        _import(renamed)
    # with new project, niche and type ids too: its versions are this store's
    records = [json.loads(line) for line in renamed]
    for r in records:
        if r["record"] in ("project", "niche", "type"):
            r["id"] = str(uuid.uuid4())
    with pytest.raises(InvalidInput, match="already holds 1 of the versions"):
        _import([transfer.dumps(r) for r in records])
    assert "xfer-renamed" not in {x["slug"] for x in service.list_projects()}


def test_only_the_named_projects_are_exported_or_imported(source, tmp_path):
    a, b = _slug(), _slug()
    for s in (a, b):
        service.create_project(s)
        _save(s, type="idea", content=f"Write the runbook for {s} restores.")
    with pytest.raises(NotFound, match="no project 'nope' to export"):
        transfer.export([a, "nope"])
    lines = transfer.export([a, b]).lines
    _fresh("sqlite", tmp_path, "transfer_target")
    with pytest.raises(NotFound, match="holds no project 'nope'"):
        _import(lines, projects=["nope"])
    assert [r.slug for r in _import(lines, projects=[b]).projects] == [b]
    assert {x["slug"] for x in service.list_projects()} >= {b}
    assert a not in {x["slug"] for x in service.list_projects()}


# --------------------------------------------------------------------------- concurrency


def test_an_export_reads_one_moment_however_the_store_changes(source, monkeypatch):
    """A write that lands while an export reads its tables is wholly in the file or not
    at all: here a niche and an entry in it, committed after the niches were read."""
    p = _slug()
    service.create_project(p)
    _save(p, type="idea", content="Snapshot the store before each export.")
    real = transfer_out.get_store

    class Store:
        def __init__(self):
            self.store = real()

        def snapshot(self):
            outer = self.store.snapshot()

            class Wrapped:
                def __enter__(self):
                    self.tx = outer.__enter__()
                    original = self.tx.niche_rows

                    def niche_rows(project_id):
                        rows = original(project_id)
                        writer = threading.Thread(target=lambda: _save(
                            p, type="idea", niche="later", create_missing=True,
                            content="Arrived while the export was reading."))
                        writer.start()
                        writer.join(30)
                        return rows

                    self.tx.niche_rows = niche_rows
                    return self.tx

                def __exit__(self, *exc):
                    return outer.__exit__(*exc)

            return Wrapped()

    monkeypatch.setattr(transfer_out, "get_store", Store)
    lines = transfer.export([p]).lines
    monkeypatch.setattr(transfer_out, "get_store", real)
    assert not [line for line in lines if "Arrived while" in line or '"later"' in line]
    assert transfer.parse(lines)  # and the file it wrote is whole
    assert [line for line in transfer.export([p]).lines if "Arrived while" in line]


def test_a_project_created_meanwhile_is_planned_again_not_a_crash(source, tmp_path, monkeypatch):
    """The lock can't hold a project that doesn't exist yet: one another writer creates
    after the import planned to create it meets the import's insert. The import starts
    over and plans against it (here: fills it), as every write retries a lost race."""
    p = _slug()
    service.create_project(p)
    _save(p, type="idea", content="Restore drills on a copy first.")
    lines = transfer.export([p]).lines
    _fresh("sqlite" if source.startswith("sqlite") else "postgres", tmp_path, "transfer_target")
    real_plans, calls = transfer._plans, []

    def plans(tx, chosen, replace):
        planned = real_plans(tx, chosen, replace)
        calls.append([pl.target is None for pl in planned])
        if len(calls) == 1:  # another writer commits the project now
            writer = threading.Thread(target=lambda: service.create_project(p))
            writer.start()
            writer.join(0.5)  # SQLite: it waits on the import's lock; Postgres: it commits
            calls.append(writer)
        return planned

    monkeypatch.setattr(transfer, "_plans", plans)
    report = _import(lines)
    writer = calls[1]
    writer.join(30)
    # SQLite serializes: the writer found the import's project; Postgres: the import met
    # the writer's and planned again, filling it
    assert [r.action for r in report.projects] in (["created"], ["filled"])
    assert service.get_items(["#1"], project=p).items[0].summary == "Restore drills on a copy first."
    if not source.startswith("sqlite"):
        assert len([c for c in calls if isinstance(c, list)]) == 2 and report.projects[0].action == "filled"


def test_a_write_to_a_project_waits_for_its_import(source, tmp_path, monkeypatch):
    """The import holds every project it fills: a write meanwhile waits, then draws a
    number past the imported ones (never one of them)."""
    p = _slug()
    service.create_project(p)
    for t in ("Restore drills every quarter.", "Time each restore drill."):
        _save(p, type="idea", content=t)
    lines = transfer.export([p]).lines
    kind = "sqlite" if source.startswith("sqlite") else "postgres"
    _fresh(kind, tmp_path, "transfer_target")
    service.create_project(p)  # the target has it, holding nothing: the import fills it
    real_restore = transfer._restore
    result, done = {}, threading.Event()

    def write():
        result["r"] = _save(p, type="idea", content="Arrived during the import.")
        done.set()

    def restore(tx, plans):
        writer = threading.Thread(target=write)
        writer.start()
        result["thread"] = writer
        assert not done.wait(0.5), "a write landed in a project being imported"
        real_restore(tx, plans)

    monkeypatch.setattr(transfer, "_restore", restore)
    _import(lines)
    result["thread"].join(30)
    assert result["r"].item == "#3"
    assert [e.item for e in service.list_items(p).entries] == ["#3", "#2", "#1"]


# --------------------------------------------------------------------------- the CLI


def _cli(*args: str, url: str, ok: bool = True, **kw):
    """A local command against ``url``: named in its data folder's config.env, which is
    where a local client reads its store (a folder of its own per store)."""
    from typer.testing import CliRunner

    from mayinsa import names
    from mayinsa.interfaces.cli import app

    data = _DATA_DIRS.setdefault(url, Path(tempfile.mkdtemp(dir=_DATA_ROOT.name)))
    (data / names.CONFIG_FILE).write_text(f"DATABASE_URL={url}\n", encoding="utf-8")
    result = CliRunner().invoke(app, list(args), env={names.DATA_DIR_ENV: str(data)}, **kw)
    assert (result.exit_code == 0) is ok, (result.stdout, result.stderr)
    return result


def test_the_cli_moves_a_project_through_a_file(source, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # a local command reads its folder's binding
    p = _slug()
    refs = _session(p)
    file = tmp_path / "backup.jsonl"
    done = _cli("export", "--project", p, "-o", str(file), url=source)
    assert done.stdout.startswith(f"exported 1 project(s) ({p}): ") and "to " in done.stdout
    assert file.read_bytes().endswith(b"}\n") and b"\r\n" not in file.read_bytes()
    assert not (tmp_path / "backup.jsonl.partial").exists()
    # to standard output: the lines alone (the summary goes to stderr), the file's bytes
    piped = _cli("export", "--project", p, url=source)
    assert piped.stdout_bytes == file.read_bytes() and "exported 1 project(s)" in piped.stderr
    # `-o -` is standard output too, as `import -` reads standard input
    dash = _cli("export", "--project", p, "-o", "-", url=source)
    assert dash.stdout_bytes == file.read_bytes() and not (tmp_path / "-").exists()
    # a file it can't write is said, and leaves no partial file behind
    (tmp_path / "a-folder").mkdir()
    failed = _cli("export", "--project", p, "-o", str(tmp_path / "a-folder"), url=source,
                  ok=False)
    assert f"can't write {tmp_path / 'a-folder'}" in failed.stderr
    assert not (tmp_path / "a-folder.partial").exists()

    target = _fresh("sqlite", tmp_path, "transfer_target")
    dry = _cli("import", str(file), "--dry-run", url=target)
    assert dry.stdout.splitlines()[0].startswith("would import into ")
    assert f"  {p}  created   " in dry.stdout and dry.stdout.endswith("dry run: nothing was written\n")
    assert p not in {x["slug"] for x in service.list_projects()}
    real = _cli("import", "-", url=target, input=file.read_bytes())
    assert real.stdout.startswith("imported into ") and f"  {p}  created   " in real.stdout
    _activate(target)
    assert service.get_items([refs["kept"]], project=p).items[0].item == refs["kept"]
    # again: refused in words, or as JSON with --json
    again = _cli("import", str(file), url=target, ok=False)
    assert f"project '{p}' already holds something here" in again.stderr and not again.stdout
    as_json = _cli("import", str(file), "--json", url=target, ok=False)
    assert json.loads(as_json.stdout)["error"] == "InvalidInput"
    report = json.loads(_cli("import", str(file), "--json", "--replace", url=target).stdout)
    assert [(r["slug"], r["action"]) for r in report["projects"]] == [(p, "replaced")]


def test_the_cli_refuses_what_it_cannot_read(source, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    missing = _cli("import", str(tmp_path / "nope.jsonl"), url=source, ok=False)
    assert "InvalidInput: can't read" in missing.stderr
    binary = tmp_path / "photo.jsonl"
    binary.write_bytes(b"\x89PNG\r\n\x1a\n\xff\xfe")
    assert "is not UTF-8 text" in _cli("import", str(binary), url=source, ok=False).stderr
    cut = tmp_path / "cut.jsonl"
    _cli("export", "-o", str(cut), url=source)
    cut.write_bytes(b"".join(cut.read_bytes().splitlines(keepends=True)[:-1]))
    said = _cli("import", str(cut), url=source, ok=False).stderr
    assert "without its end record: it was cut short" in said and "Traceback" not in said
    gone = _cli("export", "--project", "no-such-project", url=source, ok=False)
    assert "NotFound: no project 'no-such-project' to export" in gone.stderr


def test_the_cli_refuses_a_store_at_another_schema_level(source, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from mayinsa import migrate

    level = migrate.schema_levels()[1]
    # a server's store not yet migrated (a newer one is refused before, by every local
    # start: local.startup.prepare)
    monkeypatch.setattr(migrate, "schema_levels", lambda: (level, level + 1))
    said = _cli("export", url=source, ok=False).stderr
    assert f"the store is at schema level {level}, this release" in said
    said = json.loads(_cli("import", "-", "--json", url=source, ok=False, input="").stdout)
    assert f"at schema level {level}, this release" in said["message"]


@pytest.mark.postgres_only
def test_an_export_of_a_store_missing_data_steps_says_so(db, project, tmp_path, monkeypatch):
    """A store that has not had a data step yet: an export says so, and an import of the file
    refuses until it ran there."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(transfer_out, "discover", lambda: [SimpleNamespace(ID="2099_01_01_a")])
    file = tmp_path / "early.jsonl"
    done = _cli("export", "--project", project, "-o", str(file), url=db.url)
    assert "note: this store has not applied data step(s) " in done.stderr
    try:
        target = _fresh("sqlite", tmp_path, "transfer_target")
        said = _cli("import", str(file), url=target, ok=False).stderr
        assert "line 1: the store it came from had not applied data step(s)" in said
    finally:
        _activate(db.url)  # the project fixture removes its project from this store


# --------------------------------------------------------------------------- the file


def test_an_import_indexes_every_trigram_a_write_would(source, tmp_path, monkeypatch):
    """A SQLite import writes the similarity index in sorted batches, not row by row
    with each version: the rows and counts must be exactly what writing each version
    would have made (search and near-duplicate checks rely on it being exact). Small
    batches, so the flush between them runs too."""
    from mayinsa.core import trigram
    from mayinsa.store import get_store
    from mayinsa.store import sqlite as sqlite_store

    p = _slug()
    _session(p)
    lines = transfer.export([p]).lines
    _fresh("sqlite", tmp_path, "transfer_target")
    monkeypatch.setattr(sqlite_store, "_TRIGRAM_BATCH", 50)
    with get_store().read() as tx:
        cache = tx.conn.execute("PRAGMA cache_size").fetchone()["cache_size"]
    _import(lines)
    with get_store().read() as tx:
        # the bulk load's page cache was the import's only: the connection is as it was
        assert tx.conn.execute("PRAGMA cache_size").fetchone()["cache_size"] == cache
        rows = tx.conn.execute("SELECT m.id, g.trigram FROM fg_memory_trigrams g "
                               "JOIN fg_memories m ON m.seq = g.seq").fetchall()
        counts = {r["trigram"]: r["n"] for r in tx.conn.execute(
            "SELECT trigram, n FROM fg_trigram_counts WHERE n > 0").fetchall()}
        contents = {r["id"]: r["content"] for r in tx.conn.execute(
            "SELECT id, content FROM fg_memories").fetchall()}
    expected = {(i, g) for i, text in contents.items() for g in trigram.trigrams(text)}
    assert sorted((r["id"], r["trigram"]) for r in rows) == sorted(expected)
    tally: dict[str, int] = {}
    for _, g in expected:
        tally[g] = tally.get(g, 0) + 1
    assert counts == tally
    # and the store finds by similarity what it holds
    found = service.search(p, "Add a doctor command for synced folders").entries
    assert found and found[0].summary == "Add a doctor command that warns on synced folders."


def test_an_export_carries_every_column_the_schema_has(source):
    """A column a later migration adds must travel (store/sql.py's lists, and a new
    format version), or be named here as the store's own derived data; otherwise an
    export would drop it in silence."""
    from mayinsa.store.sql import (
        LINK_COLUMNS,
        NICHE_COLUMNS,
        PROJECT_COLUMNS,
        TYPE_COLUMNS,
        VERSION_COLUMNS,
    )

    derived = {"fg_projects": {"owner_user_id", "workspace_id"},  # whose it is there
               "fg_niches": {"parent_id"},  # what its path says
               "fg_memories": {"actor_user_id", "dedup_hash", "embedding_status", "embedding", "seq",
                               "search_tsv", "body_tsv"},
               "fg_links": {"project_id"}}  # the project's: the record names its slug
    tables = {"fg_projects": PROJECT_COLUMNS, "fg_niches": NICHE_COLUMNS,
              "fg_types": TYPE_COLUMNS, "fg_memories": VERSION_COLUMNS,
              "fg_links": LINK_COLUMNS}
    for table, exported in tables.items():
        assert columns_of(source, table) - derived.get(table, set()) == set(exported), table


def columns_of(url: str, table: str) -> set[str]:
    from mayinsa.store import get_store

    with get_store().read() as tx:
        if url.startswith("sqlite"):
            return {r["name"] for r in tx.conn.execute(f"PRAGMA table_info({table})")}
        tx.cur.execute("SELECT column_name FROM information_schema.columns "
                       "WHERE table_name = %s", (table,))
        return {r["column_name"] for r in tx.cur.fetchall()}


def test_export_excludes_server_only_tables_and_agent_keys(source):
    """Every fg_* table is explicitly classified (exported memory vs server-only/operational),
    and hosted per-agent keys never leak into a JSONL export."""
    if source.startswith("sqlite"):
        return
    from mayinsa.core import agent_keys
    from mayinsa.db import tx
    from mayinsa.store import get_store

    exported_tables = {"fg_projects", "fg_niches", "fg_types", "fg_memories", "fg_links"}
    excluded_tables = {
        "fg_audit_log", "fg_deploy_migrations", "fg_migrations",
        "fg_users", "fg_oauth_state", "fg_oauth_approvals", "fg_agent_keys", "fg_account_tokens",
        "fg_workspaces", "fg_workspace_members", "fg_tool_calls", "fg_route_times", "fg_faults",
    }
    with get_store().read() as rtx:
        rtx.cur.execute(
            r"SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
            r"AND tablename LIKE 'fg\_%' ESCAPE '\'"
        )
        have = {r["tablename"] for r in rtx.cur.fetchall()}
    assert have == exported_tables | excluded_tables

    p = _slug()
    service.create_project(p)
    service.remember(project=p, niche=None, type="idea", content="Export exclusion check item.")
    k = agent_keys.create_key("export-secret-bot", default_project=p)
    try:
        blob = "\n".join(transfer.export([p]).lines)
        assert k["key"] not in blob
        assert k["key_prefix"] not in blob
        assert k["id"] not in blob
    finally:
        with tx() as cur:
            cur.execute("DELETE FROM fg_agent_keys WHERE id = %s", (k["id"],))
            cur.execute("DELETE FROM fg_projects WHERE slug = %s", (p,))


def test_the_file_is_canonical_and_complete(source):
    p = _slug()
    _session(p)
    exported = transfer.export([p])
    records = [json.loads(line) for line in exported.lines]
    assert records[0]["record"] == "export" and records[0]["format"] == transfer.FORMAT
    # a file says every step its store has had, those that ask nothing of an import too
    assert records[0]["data_steps"] == sorted(m.ID for m in post_deploy.discover())
    assert records[-1] == {"record": "end", **exported.counts}
    assert [r["record"] for r in records[1:-1]] == sorted(
        (r["record"] for r in records[1:-1]),
        key=list(transfer.RECORDS).index)
    for line, record in zip(exported.lines, records):
        assert line == transfer.dumps(record)  # sorted keys, no spaces: one spelling
    versions = [r for r in records if r["record"] == "version"]
    assert [(v["item_no"], v["recorded_at"]) for v in versions] == sorted(
        (v["item_no"], v["recorded_at"]) for v in versions)
    assert all(re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z", v["recorded_at"])
               for v in versions)
    assert {"dedup_hash", "embedding_status", "seq"}.isdisjoint(versions[0])
    links = [r for r in records if r["record"] == "link"]
    assert {r["kind"] for r in links} >= {"merged_into"}
