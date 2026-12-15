"""The same writes read the same on both stores, byte for byte.

Budgets are measured on the rendered text, and agents parse it, so a pack or a list must
not change with the store: the same rows in the same order, the same tags, the same
metadata key order, the same numbers. This drives one session of writes through the
service on Postgres and on a fresh SQLite file and compares every read it renders, with
only the version ids (random per store) masked. The slugs, keys and metadata are chosen
where the two engines could disagree: hyphens and slashes next to letters (a locale
collation reorders them), nested metadata keys of different lengths (jsonb reorders
them), numbers in metadata, a body, a merge, a status change, a forget and a purge.

Two differences are known and left out on purpose, both in which words match by term
(similarity matching is identical): the stemmers (Porter on SQLite, Snowball on
Postgres: 'week' finds 'weekly' on Postgres only), and words joined by punctuation
(SQLite splits each into its parts; Postgres keeps hosts, emails, URLs and versions
whole: 'local-mode' finds 'local mode' and 'acme.io' finds 'help@acme.io' by term on
SQLite only). Searches here use words where the two agree.
"""

from __future__ import annotations

import json
import re
import uuid

import pytest

from mayinsa.core import render, service
from mayinsa.identity import Caller, acting_as
from mayinsa.migrate import apply_migrations
from tests.conftest import _TEST_DB, _activate
from tests.sql import tx

pytestmark = pytest.mark.postgres_only  # drives both stores itself

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# the two sessions run moments apart: a full time differs, the date a line prints doesn't
_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})")


def _session(p: str) -> dict[str, str]:
    service.create_project(p, title="Parity")
    for niche in ("gtm/x", "gtma", "gtm-a"):
        service.create_niche(p, niche)
    for slug in ("brand-x", "branda"):
        service.create_type(p, slug, kind="rule", subject_keys=["aspect"], priority=90)

    def save(**kw):
        r = service.remember(project=p, niche=kw.pop("niche", None), **kw)
        assert r.status.value in ("stored", "updated"), r.reason
        return r

    decision = save(type="decision", content="Use SQLite for the local store.",
                    metadata={"topic": "storage", "zz": 1, "a": [1, {"bb": 2, "a": 1.5}]},
                    body="Zero setup; one file.\nWAL keeps readers going.")
    save(type="brand-x", niche="gtm/x", content="On X, lead with the number.",
         metadata={"aspect": "x lead"})
    save(type="branda", niche="gtma", content="Keep the tone dry on every channel.",
         metadata={"aspect": "tone"})
    save(type="decision", niche="gtm-a", content="Publish the benchmark before the launch.",
         metadata={"topic": "benchmark"}, origin="agent")
    ideas = [save(type="idea", content=text, fields=fields) for text, fields in (
        ("Ship a stdio MCP entrypoint for local mode.", {"impact": 4, "effort": 2, "confidence": 3}),
        ("Export every item as Markdown for review in PRs.", {"impact": 3, "effort": 3, "confidence": 4}),
        ("Ship a stdio MCP entry point for the local mode.", {}),
        ("Add a doctor command that warns on synced folders.", {"impact": 2, "effort": 1, "confidence": 5}),
        ("Count tokens on the rendered pack, not the JSON.", {}),
    )]
    for i in range(3):
        save(type="progress", content=f"Shipped slice {i}: the store passes its suite {i + 1} time(s).")
    save(type="research", niche="gtm/x", content="Threads with a figure in the first line get more replies.",
         body="Sampled 40 threads.")
    save(type="dead-end", content="Do not prefilter trigrams with FTS5's trigram tokenizer.",
         metadata={"approach": "fts5 trigram prefilter"}, body="It pads words differently.")
    # Named agents (hyphen vs letter order tests byte-wise collation parity on group_by="agent")
    with acting_as(Caller(actor="local", client="claude-code", agent="bot-a",
                          default_niche="gtm/x")):
        save(type="idea", content="Collect weekly customer quotes for product notes.")
    with acting_as(Caller(actor="local", client="codex", agent="bota")):
        save(type="idea", content="Track onboarding dropoff after step two.")
    # Coordination board: claim, progress note, blocker, and filtered reads
    with acting_as(Caller(actor="local", client="claude-code", agent="bot-a")):
        service.board_claim(p, ideas[0].item, ttl_minutes=30, note="building stdio bridge")
        service.board_note(p, ideas[0].item, "handshake passes")
    with acting_as(Caller(actor="local", client="codex", agent="bota")):
        service.board_claim(p, ideas[3].item, ttl_minutes=30)
        service.board_stage(p, ideas[3].item, "blocked", blocked_on=ideas[0].item,
                            note="waiting on stdio bridge")
        # Agent-to-agent handoff notes -- separated around updates so created_at is distinct
        service.handoff_send(p, "Verify stdio handshake before unblocking doctor.",
                             item=ideas[0].item, to_agent="bot-a", ttl_hours=24)
    service.update(ideas[2].item, project=p, merged_into=ideas[0].item)
    service.update(ideas[1].item, project=p, status="done")
    service.update(ideas[3].item, project=p, body="Check OneDrive, Dropbox and WSL drvfs paths.")
    with acting_as(Caller(actor="local", client="codex", agent="bota")):
        service.handoff_send(p, "General gtm/x shift note for next agent.",
                             niche="gtm/x", ttl_hours=24)
    service.update(decision.item, project=p, content="Use SQLite for the local store, WAL mode.")
    service.forget(ideas[4].item, project=p)
    gone = save(type="idea", content="A note saved by mistake with a secret in it.")
    service.forget(gone.item, project=p, force=True)

    every = [f"#{n}" for n in range(1, 20)]
    out = {
        "pack": render.context(service.context(p)),
        "pack gtm/x": render.context(service.context(p, niche="gtm/x")),
        "pack rules only": render.context(service.context(p, budget_tokens=0)),
        # ranked reads: the same matches in the same order with the same scores
        "pack hint": render.context(service.context(p, hint="local store for the stdio mode")),
        "search": render.search(service.search(p, "ship local mode store")),
        "search history": render.search(service.search(p, "SQLite store", include_superseded=True)),
        "search body": repr(service.search(p, "OneDrive drvfs").model_dump(mode="json")),
        "list": render.page(service.list_items(p)),
        "list all": render.page(service.list_items(p, status="all")),
        "list oldest": render.page(service.list_items(p, sort="oldest", status="all")),
        "list touched": render.page(service.list_items(p, sort="touched")),
        "list roi": render.page(service.list_items(p, sort="roi")),
        "list by type": render.page(service.list_items(p, group_by="type", status="all")),
        "list by agent": render.page(service.list_items(p, group_by="agent", status="all")),
        "list agent": render.page(service.list_items(p, agent="bot-a", since="24h", status="all")),
        "list gtm": render.page(service.list_items(p, niche="gtm", status="all")),
        "get": render.get(service.get_items(every, project=p, history=True)),
        # what HTTP /v1 sends: every field, dicts in the order the store hands them back
        "get json": json.dumps(service.get_items(every, project=p, history=True)
                               .model_dump(mode="json")),
        "proposals": render.proposals(service.proposals(project=p)),
        "proposal counts": repr(service.proposal_counts(project=p)),
        "board": render.board_view(service.board_show(p)),
        "board blocked": render.board_view(service.board_show(p, stage="blocked")),
        "list claimed": render.page(service.list_items(p, claimed_by="bot-a")),
        "list stage blocked": render.page(service.list_items(p, stage="blocked")),
        "board counts": repr(service.board_counts(project=p)),
        "handoffs": render.handoff_list(service.handoff_list(p)),
        "handoff counts": repr(service.handoff_counts(project=p)),
        "types": repr(service.list_types(p)),
        "niches": repr(service.list_niches(p)),
    }
    return {
        k: re.sub(
            r"\(\d+[dhm](?: \d+[hm])? left\)",
            "(<rem> left)",
            re.sub(
                r'"remaining_seconds": \d+',
                '"remaining_seconds": <rem>',
                _TIME.sub("<time>", _UUID.sub("<id>", v)),
            ),
        )
        for k, v in out.items()
    }


def test_the_same_writes_read_the_same_on_both_stores(db, tmp_path):
    slug = f"parity-{uuid.uuid4().hex[:8]}"
    lite_url = "sqlite:///" + (tmp_path / "parity.db").as_posix()
    try:
        on_postgres = _session(slug)
        _activate(lite_url)
        apply_migrations(include_optional=False)
        on_sqlite = _session(slug)
    finally:
        _activate(_TEST_DB)
        with tx() as cur:
            cur.execute("DELETE FROM fg_projects WHERE slug = %s", (slug,))
    for read in on_postgres:
        assert on_sqlite[read] == on_postgres[read], read
