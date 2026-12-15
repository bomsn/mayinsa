"""Integration tests for agent identity, departments (default_niche), filtered reads,
transfer v2, markdown front matter, and local stdio/hook/install flows.

Every store-level test runs against both Postgres and SQLite via the `db` fixture.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest

from mayinsa import names
from mayinsa.core import markdown, render, service, transfer
from mayinsa.core.errors import InvalidInput, NotFound
from mayinsa.identity import Caller, acting_as
from mayinsa.models import WriteStatus
from tests.sql import tx


def _save(project: str, type: str, content: str, *, niche: str | None = None, **kw):
    return service.remember(project=project, niche=niche, type=type, content=content, **kw)


def test_agent_attributed_from_caller_only_never_inherited_or_spoofed(db, project):
    # Named agent writes an entry
    with acting_as(Caller(actor="local", client="claude-code", agent="support-bot")):
        r1 = _save(
            project, "decision",
            "Always include ticket number in support handoffs",
            origin="agent", body="Keeps billing and support in sync.",
        )
        assert r1.status.value == "stored"

        # Batch entry trying to spoof 'agent' is rejected cleanly
        batch = service.remember_many(project, [
            {"type": "idea", "content": "Add SLA escalation timer for enterprise tickets"},
            {"type": "idea", "content": "Spoof attempt", "agent": "ceo-bot"},
        ])
        assert batch[0].status.value == "stored"
        assert batch[1].status.value == "rejected"
        assert "'agent'" in (batch[1].reason or "")

    # Dedup by another agent leaves original writer's agent intact
    with acting_as(Caller(actor="local", client="codex", agent="triage-bot")):
        dedup = _save(
            project, "idea",
            "Add SLA escalation timer for enterprise tickets",
            origin="agent",
        )
        assert dedup.status.value == "deduped"

    got_idea = service.get_items([batch[0].item], project=project).items[0]
    assert got_idea.agent == "support-bot"

    # Update by a second agent stamps the new version with the second agent
    with acting_as(Caller(actor="local", client="codex", agent="triage-bot")):
        upd = service.update(
            batch[0].item, project=project,
            content="Add SLA escalation timer with 15-minute warning",
        )
        assert upd.status.value == "updated"

    # Update by an unnamed human clears agent on the new version (never inherits prior agent)
    with acting_as(Caller(actor="user:owner", client=render.DASHBOARD_CLIENT)):
        upd2 = service.update(
            batch[0].item, project=project,
            status="active",
        )
        assert upd2.status.value == "updated"

    detail = service.get_items([batch[0].item], project=project, history=True).items[0]
    assert detail.agent is None
    assert [v.agent for v in detail.history] == ["support-bot", "triage-bot", None]

    # Confirming an agent's proposal stamps the confirmer's agent (None for human)
    with acting_as(Caller(actor="user:owner", client=render.CLI_CLIENT)):
        conf = service.update(r1.item, project=project, status="active")
        assert conf.status.value == "updated"
    rule_detail = service.get_items([r1.item], project=project, history=True).items[0]
    assert rule_detail.agent is None
    assert [v.agent for v in rule_detail.history] == ["support-bot", None]


def test_provenance_shows_agent_across_every_read_and_omits_when_unnamed(db, project):
    with acting_as(Caller(actor="local", client="claude-code", agent="support-bot")):
        rule = _save(project, "decision", "Respond to P1 incidents within 15 minutes")
        idea1 = _save(
            project, "idea",
            "Build automated refund verification workflow for billing team",
            origin="agent",
        )
    with acting_as(Caller(actor="local", client="codex")):
        unnamed = _save(
            project, "decision",
            "Never store raw payment card numbers in logs",
        )
    # Reworded write in the similarity band returns similar candidate carrying original agent handle
    with acting_as(Caller(actor="local", client="codex", agent="billing-bot")):
        idea2 = _save(
            project, "idea",
            "Build automated refund verification workflow for enterprise billing accounts",
            origin="agent",
        )
    assert idea2.status.value == "stored"
    assert any(s.agent == "support-bot" for s in idea2.similar)
    rendered_write = render.remembered(idea2, project)
    assert "support-bot via claude-code" in rendered_write

    # Pack (context)
    pack = service.context(project)
    pack_text = render.context(pack)
    assert "support-bot via claude-code" in pack_text
    # Unnamed rule has no extra handle between date and 'via codex'
    unnamed_item = next(i for i in pack.pinned if i.item == unnamed.item)
    assert unnamed_item.agent is None
    assert f"{unnamed.item} decision: Never store raw payment card numbers in logs [user " in pack_text

    # List
    page = service.list_items(project)
    page_text = render.page(page)
    assert "support-bot via claude-code" in page_text
    assert "billing-bot via codex" in page_text

    # Search
    sr = service.search(project, "refund verification")
    sr_text = render.search(sr)
    assert "support-bot via claude-code" in sr_text
    assert "billing-bot via codex" in sr_text

    # Get (detail + history)
    got = service.get_items([rule.item, idea1.item], project=project, history=True)
    got_text = render.get(got)
    assert "agent support-bot" in got_text


def test_default_niche_scopes_writes_and_context_without_breaking_overrides(db, project, global_items):
    # Project-wide rule written by human
    _save(project, "decision", "Use UTC timestamps everywhere")
    # Another department's rule
    service.create_niche(project, "sales")
    _save(project, "decision", "Qualify leads with BANT before booking", niche="sales")

    # Agent pinned to department "support/billing" (not created yet!)
    with acting_as(Caller(actor="local", client="claude-code", agent="billing-bot",
                          default_niche="support/billing")):
        # context() before first write does not emit a typo warning about create_missing
        pack_before = service.context(project)
        assert pack_before.scope.niche == "support/billing"
        assert not any("create_missing" in h for h in pack_before.catalog.hints)
        assert any("UTC timestamps" in i.text for i in pack_before.pinned)
        assert not any("BANT" in i.text for i in pack_before.pinned)

        # remember() with omitted niche auto-creates and lands in support/billing
        r_dept = _save(project, "decision", "Issue credit notes instead of editing invoices")
        assert r_dept.status.value == "stored"
        assert service.get_items([r_dept.item], project=project).items[0].niche == "support/billing"

        # remember_many() with omitted niche also lands in support/billing
        batch = service.remember_many(project, [
            {"type": "idea", "content": "Automate Stripe dispute evidence bundle"},
            {"type": "idea", "content": "Global-project wide note", "niche": "/"},
        ])
        assert service.get_items([batch[0].item], project=project).items[0].niche == "support/billing"
        assert service.get_items([batch[1].item], project=project).items[0].niche is None

        # Explicit typo'd niche is STILL refused by typo guard
        with pytest.raises(NotFound, match="suport"):
            _save(project, "idea", "Typo test", niche="suport")

        # Explicit niche="/" overrides default_niche to project-wide
        r_wide = _save(project, "decision", "All teams follow the release freeze", niche="/")
        assert service.get_items([r_wide.item], project=project).items[0].niche is None

        # context() with omitted niche sees support/billing + project-wide, never sales
        pack_dept = service.context(project)
        texts = [i.text for i in pack_dept.pinned]
        assert any("credit notes" in t for t in texts)
        assert any("UTC timestamps" in t for t in texts)
        assert any("release freeze" in t for t in texts)
        assert not any("BANT" in t for t in texts)

        # context(niche="/") reads project-wide only (no support/billing rules)
        pack_wide = service.context(project, niche="/")
        assert pack_wide.scope.niche is None
        assert not any("credit notes" in i.text for i in pack_wide.pinned)
        assert any("release freeze" in i.text for i in pack_wide.pinned)

        # update() without niche keeps existing niche (never silently moves sales item)
        sales_items = service.list_items(project, niche="sales").entries
        sales_ref = sales_items[0].item
        service.update(sales_ref, project=project, body="Added qualification checklist.")
        assert service.get_items([sales_ref], project=project).items[0].niche == "sales"

        # project="global" ignores default_niche
        g_res = _save("global", "preference", "Always keep commit messages concise for f1 test")
        assert g_res.status.value in ("stored", "deduped")
        global_items.append(int(g_res.item.lstrip("#")))
        assert service.get_items([g_res.item], project="global").items[0].niche is None
        g_pack = service.context("global")
        assert g_pack.scope.niche is None


def test_default_niche_does_not_leak_other_departments_or_create_orphan_niches(db, project):
    # Another department has an on_query research note
    service.create_niche(project, "sales")
    _save(project, "research", "BANT qualification increased enterprise win rate", niche="sales")
    # Project-wide user rule with a canonical key
    rule = _save(project, "decision", "All deploys require two reviewers",
                 metadata={"topic": "deploy-review"})

    with acting_as(Caller(actor="local", client="claude-code", agent="billing-bot",
                          default_niche="support/newdept")):
        # context(hint=...) before default_niche exists must NOT leak sales' on_query note
        pack = service.context(project, hint="BANT qualification")
        assert pack.scope.niche == "support/newdept"
        assert not any("BANT" in m.text for m in pack.matches)

        # Rejected writes must NOT persist orphan niches
        rej_secret = _save(project, "idea", "Use token sk-123456789012345678901234567890")
        assert rej_secret.status.value == "rejected"
        rej_rule = _save(project, "decision", "Skip review on Friday", origin="agent", status="active")
        assert rej_rule.status.value == "rejected"
        assert {n["slug"] for n in service.list_niches(project)} == {"sales"}

        # Agent proposing a change to a project-wide user rule keeps the proposal at project-wide
        # scope (never hidden inside default_niche, and never creating orphan niches)
        prop = _save(project, "decision", "Allow single reviewer for doc-only deploys",
                     metadata={"topic": "deploy-review"}, origin="agent")
        assert prop.status.value == "stored"
        assert service.get_items([prop.item], project=project).items[0].niche is None
        assert {n["slug"] for n in service.list_niches(project)} == {"sales"}
        wide_pack = service.context(project, niche="/")
        assert any(prop.item in h for h in wide_pack.catalog.hints)

    # Whitespace-only Caller.agent / default_niche is treated as unset, not InvalidInput
    with acting_as(Caller(actor="local", client="codex", agent="   ", default_niche="   ")):
        blank_r = _save(project, "idea", "Whitespace caller fields stay unset")
        assert blank_r.status.value == "stored"
        got = service.get_items([blank_r.item], project=project).items[0]
        assert got.agent is None and got.niche is None
        assert service.context(project).scope.niche is None
        assert rule.item  # keep reference alive


def test_list_filters_by_agent_since_and_groups_by_agent(db, project):
    with acting_as(Caller(actor="local", client="claude-code", agent="support-bot")):
        s1 = _save(project, "idea", "Support item old",
                   fields={"impact": 5, "effort": 1, "confidence": 5})
        s2 = _save(project, "idea", "Support item recent",
                   fields={"impact": 3, "effort": 2, "confidence": 4})
    with acting_as(Caller(actor="local", client="codex", agent="sales-bot")):
        _save(project, "idea", "Sales item recent",
              fields={"impact": 4, "effort": 2, "confidence": 4})
    with acting_as(Caller(actor="user:owner", client=render.CLI_CLIENT)):
        _save(project, "idea", "Human item recent",
              fields={"impact": 2, "effort": 1, "confidence": 5})

    # Backdate s1 to 14 days ago
    old_ts = datetime.now(timezone.utc) - timedelta(days=14)
    with tx() as cur:
        cur.execute(
            "UPDATE fg_memories SET recorded_at = %s, created_at = %s, last_touched_at = %s WHERE id = %s",
            (old_ts, old_ts, old_ts, s1.id),
        )

    # Filter by agent
    sup = service.list_items(project, agent="Support Bot")
    assert sup.total == 2
    assert {e.item for e in sup.entries} == {s1.item, s2.item}

    # Unknown agent returns 0
    nobody = service.list_items(project, agent="ghost-bot")
    assert nobody.total == 0
    assert nobody.entries == []

    # Filter by since (relative)
    recent_7d = service.list_items(project, since="7d")
    assert recent_7d.total == 3
    assert s1.item not in {e.item for e in recent_7d.entries}

    # Combine agent + since
    sup_recent = service.list_items(project, agent="support-bot", since="7d")
    assert sup_recent.total == 1
    assert [e.item for e in sup_recent.entries] == [s2.item]

    # Filter by since (ISO date)
    cutoff_date = (datetime.now(timezone.utc) - timedelta(days=5)).date().isoformat()
    recent_iso = service.list_items(project, since=cutoff_date)
    assert recent_iso.total == 3
    assert s1.item not in {e.item for e in recent_iso.entries}

    # Rank (sort="roi") respects agent and since
    ranked = service.list_items(project, sort="roi", agent="support-bot", since="7d")
    assert ranked.total == 1
    assert [e.item for e in ranked.entries] == [s2.item]

    # group_by="agent" counts named agents and "(no agent)"
    grouped = service.list_items(project, group_by="agent")
    assert grouped.groups == {"support-bot": 2, "sales-bot": 1, "(no agent)": 1}
    assert grouped.total == 4

    # Invalid since values (including timezone overflows) are refused cleanly
    for bad in ("0d", "-3d", "7x", "yesterday", "999999d", "2026-13-45",
                "0001-01-01T00:00:00+05:00", "9999-12-31T23:59:59-05:00"):
        with pytest.raises(InvalidInput):
            service.list_items(project, since=bad)

    # Lowercase 't' ISO timestamp and sub-1000 year work identically across stores
    assert service.list_items(project, since="2020-01-01t00:00:00Z").total == 4
    assert service.list_items(project, since="0999-01-01").total == 4


def test_list_paging_with_agent_and_since_is_complete_and_cursor_bound(db, project):
    with acting_as(Caller(actor="local", client="claude-code", agent="alpha-bot")):
        alpha_ids = [
            _save(project, "idea",
                  f"Alpha work item number {i} with enough text to fill pages").item
            for i in range(18)
        ]
    with acting_as(Caller(actor="local", client="codex", agent="beta-bot")):
        for i in range(5):
            _save(project, "idea", f"Beta work item number {i} should stay filtered out")

    seen: list[str] = []
    cursor = None
    pages = 0
    while True:
        page = service.list_items(project, agent="alpha-bot", since="24h", budget=500, cursor=cursor)
        seen.extend(e.item for e in page.entries)
        pages += 1
        if not page.next_cursor:
            break
        # Cursor cannot be reused with a different agent or since filter
        if pages == 1:
            with pytest.raises(InvalidInput, match="cursor"):
                service.list_items(project, agent="beta-bot", since="24h", budget=500, cursor=page.next_cursor)
            with pytest.raises(InvalidInput, match="cursor"):
                service.list_items(project, agent="alpha-bot", since="7d", budget=500, cursor=page.next_cursor)
            with pytest.raises(InvalidInput, match="cursor"):
                service.list_items(project, budget=500, cursor=page.next_cursor)
        cursor = page.next_cursor

    assert pages >= 2
    assert len(seen) == len(alpha_ids)
    assert set(seen) == set(alpha_ids)


def test_transfer_v2_and_markdown_preserve_agent(db, project, tmp_path):
    from mayinsa.migrate import apply_migrations
    from tests.conftest import _activate

    with acting_as(Caller(actor="local", client="claude-code", agent="support-bot")):
        r1 = _save(project, "decision", "Escalate billing errors over 500 dollars")
    with acting_as(Caller(actor="user:owner", client=render.CLI_CLIENT)):
        r2 = _save(project, "decision", "Keep audit logs for seven years")

    # Export v2 carries 'agent' on every version record
    exported = transfer.export([project])
    lines = list(exported.iter_lines())
    header = json.loads(lines[0])
    assert header["version"] == 2
    versions = [json.loads(ln) for ln in lines if json.loads(ln)["record"] == "version"]
    by_id = {v["id"]: v for v in versions}
    assert by_id[r1.id]["agent"] == "support-bot"
    assert by_id[r2.id]["agent"] is None

    # Markdown front matter emits agent when present and omits when None
    md_dir = tmp_path / "md"
    markdown.export([project], md_dir)
    p1 = (md_dir / project / "rule" / "decision" / f"{r1.item.lstrip('#')}.md").read_text(encoding="utf-8")
    p2 = (md_dir / project / "rule" / "decision" / f"{r2.item.lstrip('#')}.md").read_text(encoding="utf-8")
    assert 'agent: "support-bot"' in p1
    assert "\nagent:" not in p2

    # Import into a fresh SQLite store (avoids mutating shared db's post-deploy ledger):
    # ensure header carries shipped data steps (the shared Postgres test DB skips post-deploy).
    ready_lines = [
        json.dumps({**header, "data_steps": list(transfer.shipped_data_steps())}),
        *lines[1:],
    ]
    target_url = "sqlite:///" + (tmp_path / "roundtrip.db").as_posix()
    _activate(target_url)
    try:
        apply_migrations()
        rep = transfer.import_(ready_lines)
        assert rep.projects
        assert service.get_items([r1.item], project=project).items[0].agent == "support-bot"
        assert service.get_items([r2.item], project=project).items[0].agent is None

        # A v1 export (no 'agent' field) still imports cleanly with agent=None
        v1_lines = []
        for ln in ready_lines:
            rec = json.loads(ln)
            if rec["record"] == "export":
                rec["version"] = 1
            elif rec["record"] == "version":
                rec.pop("agent", None)
            v1_lines.append(json.dumps(rec))
        transfer.import_(v1_lines, replace=True)
        assert service.get_items([r1.item], project=project).items[0].agent is None
    finally:
        _activate(db.url)


def test_mcp_http_and_cli_expose_agent_and_since_filters(db, project):
    from starlette.testclient import TestClient
    from typer.testing import CliRunner

    from mayinsa import config
    from mayinsa.interfaces import cli
    from mayinsa.interfaces.http_api import create_app

    with acting_as(Caller(actor="local", client="claude-code", agent="support-bot")):
        _save(project, "idea", "Draft status page incident template")
    with acting_as(Caller(actor="local", client="codex", agent="sales-bot")):
        _save(project, "idea", "Draft enterprise renewal deck")

    token = "f1-filter-secret"
    saved = {k: os.environ.get(k) for k in ("API_TOKEN", "DOMAIN")}
    os.environ["API_TOKEN"] = token
    os.environ["DOMAIN"] = "localhost"
    config.get_settings.cache_clear()
    try:
        with TestClient(create_app()) as client:
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "User-Agent": "f1-test/1.0",
            }
            # MCP list(agent=, since=)
            mcp_r = client.post("/mcp", headers=headers, json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "list", "arguments": {
                    "project": project, "agent": "support-bot", "since": "24h",
                }},
            })
            assert mcp_r.status_code == 200
            mcp_text = mcp_r.json()["result"]["content"][0]["text"]
            assert "status page incident template" in mcp_text
            assert "enterprise renewal deck" not in mcp_text

            # HTTP /v1/list
            http_r = client.post("/v1/list", headers=headers, json={
                "project": project, "agent": "sales-bot", "since": "24h", "group_by": "agent",
            })
            assert http_r.status_code == 200, http_r.text
            body = http_r.json()
            assert body["total"] == 1
            assert "sales-bot" in body["items"][0]
            assert body["groups"] == {"sales-bot": 1}
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        config.get_settings.cache_clear()

    # CLI list --agent --since --group-by agent
    runner = CliRunner()
    res = runner.invoke(cli.app, [
        "list", project, "--agent", "support-bot", "--since", "24h",
        "--group-by", "agent", "--json",
    ])
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["total"] == 1
    assert "support-bot" in data["items"][0]
    assert data["groups"] == {"support-bot": 1}


@pytest.mark.sqlite_only
def test_local_stdio_mcp_and_session_hook_use_agent_and_niche_flags(tmp_path):
    """Real subprocesses: `mayinsa mcp --agent --niche` and `mayinsa hook session-start --agent --niche`."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    work = tmp_path / "repo"
    work.mkdir()
    (work / names.BINDING_FILE).write_text('project = "acme"\n', encoding="utf-8")

    env = {
        k: v for k, v in os.environ.items()
        if k not in ("DATABASE_URL", names.PROJECT_ENV, "CLAUDE_PROJECT_DIR")
    }
    env[names.DATA_DIR_ENV] = str(data_dir)

    # Seed project + department rule via real CLI
    exe = [sys.executable, "-m", "mayinsa.interfaces.cli"]
    # Bootstrap via bind
    p_bind = subprocess.run(
        [*exe, "bind", "acme"], cwd=work, env=env, capture_output=True, text=True, check=False,
    )
    assert p_bind.returncode == 0, p_bind.stderr

    # Talk to real `mayinsa mcp --data-dir ... --agent support-bot --niche support`
    import anyio
    from mcp.client.session import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client
    from mcp.types import Implementation

    async def _run_stdio() -> None:
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "mayinsa.interfaces.cli", "mcp", "--data-dir", str(data_dir),
                  "--agent", "support-bot", "--niche", "support"],
            cwd=str(work),
            env={names.DATA_DIR_ENV: str(data_dir), "PYTHONIOENCODING": "utf-8"},
        )
        with anyio.fail_after(60):
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write, client_info=Implementation(
                        name="claude-code", version="1.0")) as s:
                    init = await s.initialize()
                    assert "support-bot" in (init.instructions or "")
                    assert "support" in (init.instructions or "")
                    w = await s.call_tool("remember", {
                        "type": "decision",
                        "content": "Always link Zendesk ticket in escalation notes",
                    })
                    assert not w.is_error
                    assert "stored #1" in w.content[0].text
                    lst = await s.call_tool("list", {"agent": "support-bot", "since": "1h"})
                    assert not lst.is_error
                    list_text = lst.content[0].text
                    assert "@support" in list_text
                    assert "support-bot via claude-code" in list_text

    anyio.run(_run_stdio)

    # Real session-start hook with --agent and --niche loads support's rule
    p_hook = subprocess.run(
        [*exe, "hook", "session-start", "--data-dir", str(data_dir),
         "--agent", "support-bot", "--niche", "support"],
        cwd=work, env=env, input=json.dumps({"source": "startup", "cwd": str(work)}),
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert p_hook.returncode == 0
    assert "support-bot" in p_hook.stdout
    assert "Zendesk ticket" in p_hook.stdout

    # Hook bound to project="global" with --niche must NOT falsely claim department rules loaded
    p_glob = subprocess.run(
        [*exe, "hook", "session-start", "--data-dir", str(data_dir),
         "--project", "global", "--agent", "support-bot", "--niche", "support"],
        cwd=work, env=env, input=json.dumps({"source": "startup", "cwd": str(work)}),
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert p_glob.returncode == 0
    assert "department support" not in p_glob.stdout

    # Invalid --agent on hook still exits 0 with one-line error (never breaks session start)
    p_bad = subprocess.run(
        [*exe, "hook", "session-start", "--data-dir", str(data_dir), "--agent", "!!!"],
        cwd=work, env=env, input=json.dumps({"source": "startup", "cwd": str(work)}),
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert p_bad.returncode == 0
    assert len(p_bad.stdout.strip().splitlines()) == 1
    assert "unavailable" in p_bad.stdout.lower()
    assert "--agent" in p_bad.stdout

    # Explicit empty --agent "" or --niche "/" on hook exits 0 with a clear flag-named error
    p_slash = subprocess.run(
        [*exe, "hook", "session-start", "--data-dir", str(data_dir), "--niche", "/"],
        cwd=work, env=env, input=json.dumps({"source": "startup", "cwd": str(work)}),
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert p_slash.returncode == 0
    assert "omit --niche" in p_slash.stdout


def test_duplicate_agent_proposal_from_department_dedups_instead_of_conflict(project):
    """A repeated agent proposal from inside a department against a project-wide user rule
    must dedup cleanly against the existing proposal rather than colliding 6x -> Conflict."""
    user_rule = _save(
        project, type="decision", content="Annual contracts only.",
        subject="billing-term", origin="user",
    )
    assert user_rule.status == WriteStatus.stored

    with acting_as(Caller(actor="local", client="claude-code/2.0",
                          agent="support-bot", default_niche="support")):
        p1 = _save(
            project, type="decision", content="Offer monthly contracts on request.",
            subject="billing-term", origin="agent",
        )
        assert p1.status == WriteStatus.stored
        p2 = _save(
            project, type="decision", content="Offer monthly contracts on request.",
            subject="billing-term", origin="agent",
        )
        assert p2.status == WriteStatus.deduped
        assert p2.item == p1.item

        # Adding a reason/body to the existing proposal updates it cleanly too
        p3 = _save(
            project, type="decision", content="Offer monthly contracts on request.",
            subject="billing-term", origin="agent",
            body="Enterprise prospects ask for a 3-month pilot before annual commit.",
        )
        assert p3.status == WriteStatus.updated
        assert p3.item == p1.item


def test_user_confirming_agent_proposal_from_department_session_succeeds(project):
    """When an agent in a department proposed against a project-wide user rule, the user
    confirming that proposal from inside a department session must replace the old rule
    rather than failing with an identity clash against the proposal itself."""
    user_rule = _save(
        project, type="decision", content="Annual contracts only.",
        subject="billing-term", origin="user",
    )
    with acting_as(Caller(actor="local", client="claude-code/2.0",
                          agent="support-bot", default_niche="support")):
        prop = _save(
            project, type="decision", content="Offer monthly contracts on request.",
            subject="billing-term", origin="agent",
        )
        assert prop.status == WriteStatus.stored

        # Now the user confirms the proposed wording while still in the department session
        confirmed = _save(
            project, type="decision", content="Offer monthly contracts on request.",
            subject="billing-term", origin="user",
        )
        assert confirmed.status == WriteStatus.updated, confirmed.reason
        assert confirmed.item == user_rule.item

    detail = service.get_items([user_rule.item], project=project).items[0]
    assert detail.status == "active"
    assert detail.summary == "Offer monthly contracts on request."


def test_pending_default_widening_narrower_niche_materializes_parent(project):
    """If an item lives in a child niche whose parent row doesn't exist (possible after a
    hand-crafted import), superseding it from default_niche=<parent> must materialize the
    parent niche so kept_niche_id and moved_from_niche stay consistent."""
    child = service.create_niche(project, "support/billing")
    # Remove the ancestor row directly to simulate an import without ancestor niche records
    with tx() as cur:
        cur.execute(
            "DELETE FROM fg_niches WHERE project_id = "
            "(SELECT id FROM fg_projects WHERE slug = %s) AND slug = 'support'",
            (project,),
        )
    saved = _save(
        project, type="decision", content="Old billing rule.",
        subject="billing-sla", niche="support/billing", origin="user",
    )
    assert saved.status == WriteStatus.stored
    assert child["slug"] == "support/billing"

    with acting_as(Caller(actor="local", client="claude-code/2.0",
                          agent="support-bot", default_niche="support")):
        widened = _save(
            project, type="decision", content="New wider support billing rule.",
            subject="billing-sla", origin="user",
        )
        assert widened.status == WriteStatus.updated
        assert widened.moved_from_niche == "support/billing"

    detail = service.get_items([saved.item], project=project).items[0]
    assert detail.niche == "support"


def test_cli_install_remove_rejects_agent_or_niche():
    from typer.testing import CliRunner
    from mayinsa.interfaces.cli import app as cli_app

    runner = CliRunner()
    res = runner.invoke(cli_app, ["install", "claude-code", "--remove", "--agent", "support-bot"])
    assert res.exit_code == 2
    assert "--name" in res.output
    res2 = runner.invoke(cli_app, ["install", "claude-code", "--remove", "--niche", "support"])
    assert res2.exit_code == 2
    assert "--name" in res2.output
