"""Weekly proposals review across both stores (Postgres and SQLite) and the CLI."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from typer.testing import CliRunner

from mayinsa import identity
from mayinsa.core import service
from mayinsa.core.errors import InvalidInput, NotFound
from mayinsa.interfaces.cli import app
from mayinsa.store import get_store
from tests.sql import fetch_all, tx

runner = CliRunner()


def _cli(*args: str) -> str:
    res = runner.invoke(app, list(args))
    assert res.exit_code == 0, f"{args}: exit={res.exit_code}\nstdout={res.stdout}\nstderr={res.stderr}"
    return res.stdout


def _backdate(memory_id: str, days: int) -> None:
    with get_store().read() as r:
        old_time = r.now() - timedelta(days=days)
    with tx() as cur:
        cur.execute(
            "UPDATE fg_memories SET recorded_at = %s, created_at = %s, updated_at = %s, "
            "last_touched_at = %s WHERE id = %s",
            (old_time, old_time, old_time, old_time, memory_id),
        )


def test_proposals_groups_by_department_then_agent_and_separates_readonly_activity(project):
    service.create_niche(project, "support")
    service.create_niche(project, "support/billing")
    service.create_niche(project, "marketing")

    with identity.acting_as(identity.Caller(actor="k1", client="claude-code", agent="billing-bot")):
        p_sub = service.remember(
            project=project, niche="support/billing", type="preference", origin="agent",
            subject="refund-limit", content="Escalate refunds over 50 dollars to finance.",
            body="Three billing disputes over 50 dollars required manual review.",
        )
        de = service.remember(
            project=project, niche="support/billing", type="dead-end", origin="agent",
            metadata={"approach": "auto-refund-all"},
            content="Auto-approving all refund requests caused abuse.",
            body="Tested on 40 tickets in November; 9 were duplicate claims.",
        )
    with identity.acting_as(identity.Caller(actor="k2", client="codex", agent="alpha-bot")):
        p_sup = service.remember(
            project=project, niche="support", type="preference", origin="agent",
            subject="incident-links", content="Link the live status page on every outage reply.",
        )
    with identity.acting_as(identity.Caller(actor="k3", client="claude-code")):
        p_root = service.remember(
            project=project, niche=None, type="decision", origin="agent",
            subject="default-timeout", content="Keep API timeout at 30 seconds.",
        )
    # Active user decision -> read-only Decisions section (NOT in proposed groups)
    d_active = service.remember(
        project=project, niche="marketing", type="decision", origin="user",
        subject="launch-day", content="Launch announcements ship on Tuesdays.",
    )
    # Retired rule -> must NOT appear in proposed rules or read-only decisions
    d_retired = service.remember(
        project=project, niche=None, type="decision", origin="user",
        subject="old-channel", content="Post weekly recaps on Friday evenings.",
    )
    service.update(d_retired.item, project=project, status="retired", origin="user")

    digest = service.proposals(project=project)
    assert (digest.total_proposed, digest.older_proposed, digest.all_proposed) == (3, 0, 3)
    assert [(g.department, g.total) for g in digest.groups] == [("support", 2), (None, 1)]
    assert [(a.agent, [i.id for i in a.items]) for a in digest.groups[0].agents] == [
        ("alpha-bot", [p_sup.id]),
        ("billing-bot", [p_sub.id]),
    ]
    assert digest.groups[0].agents[1].items[0].niche == "support/billing"
    assert digest.groups[0].agents[1].items[0].body.startswith("Three billing disputes")
    assert [(a.agent, [i.id for i in a.items]) for a in digest.groups[1].agents] == [
        (None, [p_root.id]),
    ]
    # Proposed decision p_root must NOT duplicate into read-only decisions; retired d_retired absent
    assert [d.id for d in digest.decisions] == [d_active.id]
    assert digest.decisions[0].department == "marketing"
    assert [d.id for d in digest.dead_ends] == [de.id]
    assert digest.dead_ends[0].department == "support"
    assert digest.dead_ends[0].agent == "billing-bot"
    assert digest.dead_ends[0].body.startswith("Tested on 40 tickets")


def test_proposals_window_reports_older_proposals_and_since_all_keeps_activity_recent(project):
    old_prop = service.remember(
        project=project, niche=None, type="preference", origin="agent",
        subject="old-rule", content="Use concise bullet lists in weekly summaries.",
    )
    recent_prop = service.remember(
        project=project, niche=None, type="preference", origin="agent",
        subject="new-rule", content="Include ticket IDs in escalation summaries.",
    )
    old_dec = service.remember(
        project=project, niche=None, type="decision", origin="user",
        subject="old-dec", content="Keep staging databases isolated per feature.",
    )
    recent_dec = service.remember(
        project=project, niche=None, type="decision", origin="user",
        subject="new-dec", content="Run backups every six hours.",
    )
    _backdate(old_prop.id, days=10)
    _backdate(old_dec.id, days=10)

    week = service.proposals(project=project, since="7d")
    assert (week.total_proposed, week.older_proposed, week.all_proposed) == (1, 1, 2)
    assert [i.id for g in week.groups for a in g.agents for i in a.items] == [recent_prop.id]
    assert [d.id for d in week.decisions] == [recent_dec.id]

    all_open = service.proposals(project=project, since="all")
    assert all_open.since == "all"
    assert all_open.since_at is None
    assert (all_open.total_proposed, all_open.older_proposed, all_open.all_proposed) == (2, 0, 2)
    assert {i.id for g in all_open.groups for a in g.agents for i in a.items} == {
        old_prop.id, recent_prop.id
    }
    # Read-only decisions stay scoped to 7d under since='all' so historical archives don't flood
    assert all_open.activity_since == "7d"
    assert [d.id for d in all_open.decisions] == [recent_dec.id]

    month = service.proposals(project=project, since="30d")
    assert (month.total_proposed, month.older_proposed, month.all_proposed) == (2, 0, 2)
    assert {d.id for d in month.decisions} == {old_dec.id, recent_dec.id}


def test_proposals_includes_replaces_target_and_confirm_or_decline_updates_queue_and_audits(project):
    existing = service.remember(
        project=project, niche=None, type="preference", origin="user",
        subject="reply-sla", content="Reply to support emails within 24 hours.",
    )
    with identity.acting_as(identity.Caller(actor="k1", client="claude-code", agent="support-bot")):
        counter = service.remember(
            project=project, niche=None, type="preference", origin="agent",
            subject="reply-sla", content="Reply to priority support emails within 2 hours.",
            body="Enterprise SLA requires 2-hour response.",
        )
        standalone = service.remember(
            project=project, niche=None, type="preference", origin="agent",
            subject="greeting", content="Open every ticket reply with a summary of the issue.",
        )

    digest = service.proposals(project=project)
    by_id = {i.id: i for g in digest.groups for a in g.agents for i in a.items}
    assert by_id[counter.id].replaces is not None
    assert by_id[counter.id].replaces.item == existing.item
    assert by_id[counter.id].replaces.summary == "Reply to support emails within 24 hours."
    assert by_id[standalone.id].replaces is None

    # Decline standalone -> status='retired', never deleted, audited in fg_audit_log
    declined = service.update(standalone.item, project=project, status="retired",
                              origin="user", actor="owner@example.com")
    assert declined.status.value == "updated"
    audit_rows = fetch_all(
        "SELECT memory_id, action, actor, detail FROM fg_audit_log WHERE memory_id = %s",
        (declined.id,),
    )
    assert len(audit_rows) == 1
    assert audit_rows[0]["action"] == "decline_proposal"
    assert audit_rows[0]["actor"] == "owner@example.com"
    detail = audit_rows[0]["detail"]
    if isinstance(detail, str):
        detail = json.loads(detail)
    assert detail["previous_id"] == standalone.id
    assert detail["item_no"] == int(standalone.item[1:])
    # Still readable (never deleted) and stays retired if agent repeats the same text
    live = service.get_items([standalone.item], project=project).items[0]
    assert live.status == "retired"
    with identity.acting_as(identity.Caller(actor="k1", client="claude-code", agent="support-bot")):
        repeat = service.remember(
            project=project, niche=None, type="preference", origin="agent",
            subject="greeting", content="Open every ticket reply with a summary of the issue.",
        )
    assert repeat.status.value == "deduped"
    assert service.get_items([standalone.item], project=project).items[0].status == "retired"

    # Confirm counter -> replaces existing rule through _confirm_proposal
    confirmed = service.update(counter.item, project=project, status="active",
                               origin="user", actor="owner@example.com")
    assert confirmed.status.value == "updated"
    assert confirmed.item == existing.item
    after = service.proposals(project=project)
    assert after.all_proposed == 0
    assert after.groups == []


def test_proposals_handles_gtm_hard_decisions_and_note_kind_decisions(db):
    import uuid

    gtm_slug = f"gtm-{uuid.uuid4().hex[:8]}"
    note_slug = f"note-{uuid.uuid4().hex[:8]}"
    service.create_project(gtm_slug, title="GTM Test", preset="gtm")
    service.create_project(note_slug, title="Note Decision Test")
    # Simulate a legacy project whose 'decision' type holds kind='note' (statusless)
    with tx() as cur:
        cur.execute(
            "UPDATE fg_types SET kind = 'note', surfacing_policy = 'on_query' "
            "WHERE slug = 'decision' AND project_id = (SELECT id FROM fg_projects WHERE slug = %s)",
            (note_slug,),
        )
    try:
        hd = service.remember(
            project=gtm_slug, niche=None, type="hard-decisions", origin="user",
            subject="pricing", content="Keep self-hosted free forever.",
        )
        nd = service.remember(
            project=note_slug, niche=None, type="decision", origin="user",
            content="Publish changelog on every release.",
        )
        d_gtm = service.proposals(project=gtm_slug)
        assert [d.id for d in d_gtm.decisions] == [hd.id]
        d_note = service.proposals(project=note_slug)
        assert [d.id for d in d_note.decisions] == [nd.id]
    finally:
        with tx() as cur:
            cur.execute("DELETE FROM fg_projects WHERE slug IN (%s, %s)", (gtm_slug, note_slug))


def test_proposals_filters_and_validation(project):
    service.create_niche(project, "support")
    service.create_niche(project, "marketing")
    with identity.acting_as(identity.Caller(actor="k1", agent="support-bot")):
        p1 = service.remember(project=project, niche="support", type="preference", origin="agent",
                              content="Always include order numbers in billing escalations.")
    with identity.acting_as(identity.Caller(actor="k2", agent="mkt-bot")):
        p2 = service.remember(project=project, niche="marketing", type="preference", origin="agent",
                              content="Include one customer quote per case study.")
    p3 = service.remember(project=project, niche=None, type="preference", origin="agent",
                          content="Write release notes in plain language.")

    by_agent = service.proposals(project=project, agent="support-bot")
    assert [i.id for g in by_agent.groups for a in g.agents for i in a.items] == [p1.id]

    by_dept = service.proposals(project=project, niche="marketing")
    assert [i.id for g in by_dept.groups for a in g.agents for i in a.items] == [p2.id]

    root_only = service.proposals(project=project, niche="/")
    assert [i.id for g in root_only.groups for a in g.agents for i in a.items] == [p3.id]

    counts = service.proposal_counts(project=project)
    assert counts == {"total": 3, "recent": 3}

    with pytest.raises(InvalidInput, match="since"):
        service.proposals(project=project, since="bogus")
    with pytest.raises(NotFound):
        service.proposals(project="nonexistent-project-xyz")
    with pytest.raises(NotFound):
        service.proposals(project=project, niche="nonexistent-dept")


def test_cli_proposals_text_json_filters_and_binding(project, tmp_path, monkeypatch):
    service.create_niche(project, "support")
    with identity.acting_as(identity.Caller(actor="k1", client="claude-code", agent="support-bot")):
        p = service.remember(
            project=project, niche="support", type="preference", origin="agent",
            subject="tone", content="Keep incident updates factual and calm.",
            body="Speculation increased follow-up tickets during the May outage.",
        )
        old_p = service.remember(
            project=project, niche="support", type="preference", origin="agent",
            subject="signoff", content="Sign off support replies with your name.",
        )
    _backdate(old_p.id, days=12)

    # Single project text output
    text = _cli("proposals", project)
    assert "Department: support" in text
    assert "Agent: support-bot" in text
    assert f"{p.item} preference @support:" in text
    assert "Keep incident updates factual and calm." in text
    assert "why: Speculation increased follow-up tickets" in text
    assert "1 older" in text
    assert f"--project {project}" in text

    # JSON output with --all
    raw = _cli("proposals", project, "--all", "--json")
    data = json.loads(raw)
    assert data["project"] == project
    assert data["since"] == "all"
    assert data["total_proposed"] == 2
    assert data["older_proposed"] == 0

    # All-projects view (no project arg) qualifies item refs with project#n
    all_text = _cli("proposals", "--agent", "support-bot")
    assert f"{project}{p.item}" in all_text

    # Bound folder with '.'
    monkeypatch.chdir(tmp_path)
    _cli("bind", project)
    bound_json = json.loads(_cli("proposals", ".", "--json"))
    assert bound_json["project"] == project and bound_json["total_proposed"] == 1

    # Conflicting --all and --since refused cleanly
    bad = runner.invoke(app, ["proposals", project, "--all", "--since", "30d"])
    assert bad.exit_code != 0
    assert "either" in (bad.stderr + bad.stdout).lower() or "both" in (bad.stderr + bad.stdout).lower()


def test_agent_cannot_resurrect_or_mutate_a_user_declined_rule(project):
    """H1: declining a proposal sets status='retired' and origin='user'. An agent must
    never resurrect it back to proposed/active, forge origin='user', or overwrite its
    wording/body on either update() or remember()."""
    with identity.acting_as(identity.Caller(actor="k1", client="claude-code", agent="support-bot")):
        prop = service.remember(
            project=project, niche=None, type="preference", origin="agent",
            subject="emoji-policy", content="Use celebratory emoji on every ticket reply.",
        )
    declined = service.update(prop.item, project=project, status="retired",
                              origin="user", actor="owner@example.com")
    assert declined.status.value == "updated"

    with identity.acting_as(identity.Caller(actor="k1", client="claude-code", agent="support-bot")):
        # 1. Direct update() resurrection or wording/body change -> rejected
        for kwargs, expected in (
            ({"status": "proposed"}, "retired"),
            ({"status": "active"}, "only the user"),
            ({"content": "Use at least two emoji on every ticket reply."}, "retired"),
            ({"body": "Agent invented reason."}, "retired"),
        ):
            res = service.update(prop.item, project=project, origin="agent", **kwargs)
            assert res.status.value == "rejected", (kwargs, res)
            assert expected in res.reason.lower()

        # 2. remember() with exact same text + status='proposed' or new body -> rejected
        reopen = service.remember(
            project=project, niche=None, type="preference", origin="agent",
            subject="emoji-policy", content="Use celebratory emoji on every ticket reply.",
            status="proposed",
        )
        assert reopen.status.value == "rejected"
        add_body = service.remember(
            project=project, niche=None, type="preference", origin="agent",
            subject="emoji-policy", content="Use celebratory emoji on every ticket reply.",
            body="Agent sneaking a reason onto a declined rule.",
        )
        assert add_body.status.value == "rejected"

        # 3. remember(supersedes=declined) -> rejected
        sup = service.remember(
            project=project, niche=None, type="preference", origin="agent",
            supersedes=prop.item, content="Use subtle emoji on friendly replies.",
        )
        assert sup.status.value == "rejected"

        # 4. remember() with same subject + DIFFERENT wording -> does NOT overwrite the
        # retired rule; creates a separate proposal beside it while #n stays retired/user
        alt = service.remember(
            project=project, niche=None, type="preference", origin="agent",
            subject="emoji-policy", content="Never use emoji on incident or billing replies.",
        )
        assert alt.status.value == "stored" and alt.item != prop.item

    head = service.get_items([prop.item], project=project).items[0]
    assert (head.status, head.origin, head.summary, head.body) == (
        "retired", "user", "Use celebratory emoji on every ticket reply.", None
    )


def test_declining_via_remember_also_writes_decline_proposal_audit(project):
    """M1: declining a proposal through remember(..., status='retired') writes the same
    decline_proposal audit row as update(..., status='retired')."""
    prop = service.remember(
        project=project, niche=None, type="preference", origin="agent",
        subject="font-size", content="Use 14px minimum body copy on marketing pages.",
    )
    declined = service.remember(
        project=project, niche=None, type="preference", origin="user",
        supersedes=prop.item, content="Use 14px minimum body copy on marketing pages.",
        status="retired", created_by="owner@example.com",
    )
    assert declined.status.value == "updated"
    rows = fetch_all(
        "SELECT action, actor FROM fg_audit_log WHERE memory_id = %s",
        (declined.id,),
    )
    assert rows == [{"action": "decline_proposal", "actor": "owner@example.com"}]


def test_proposals_truncation_orders_by_saved_at_not_bumped_touched_at(project):
    """H3: deduping an older proposal bumps last_touched_at without changing saved_at.
    Under limit=2, the two newest-saved proposals must be kept, never crowded out by a
    re-touched older one."""
    p1 = service.remember(project=project, niche=None, type="preference", origin="agent",
                          subject="s1", content="Rule one saved earliest in the week.")
    p2 = service.remember(project=project, niche=None, type="preference", origin="agent",
                          subject="s2", content="Rule two saved in the middle of the week.")
    p3 = service.remember(project=project, niche=None, type="preference", origin="agent",
                          subject="s3", content="Rule three saved most recently in the week.")
    _backdate(p1.id, days=5)
    _backdate(p2.id, days=3)
    _backdate(p3.id, days=1)
    # Dedup p1 now -> advances last_touched_at to today while recorded_at stays 5d ago
    deduped = service.remember(project=project, niche=None, type="preference", origin="agent",
                               subject="s1", content="Rule one saved earliest in the week.")
    assert deduped.status.value == "deduped"

    digest = service.proposals(project=project, limit=2)
    assert digest.total_proposed == 3 and digest.proposed_truncated is True
    returned_ids = [i.id for g in digest.groups for a in g.agents for i in a.items]
    assert returned_ids == [p3.id, p2.id]


def test_proposals_prevents_cross_kind_duplicates_and_validates_inputs(project):
    """M5 + L3: a rule-kind dead-end waits only in proposed rules (never duplicated into
    read-only dead_ends); boolean limit and malformed niche are refused even with no matches."""
    with tx() as cur:
        cur.execute(
            "UPDATE fg_types SET kind = 'rule', surfacing_policy = 'always' "
            "WHERE slug = 'dead-end' AND project_id = (SELECT id FROM fg_projects WHERE slug = %s)",
            (project,),
        )
    prop_de = service.remember(
        project=project, niche=None, type="dead-end", origin="agent",
        metadata={"approach": "polling-100ms"},
        content="Polling every 100ms exhausted Postgres connection limits.",
    )
    digest = service.proposals(project=project)
    assert [i.id for g in digest.groups for a in g.agents for i in a.items] == [prop_de.id]
    assert digest.dead_ends == [] and digest.dead_ends_total == 0

    with pytest.raises(InvalidInput, match="limit"):
        service.proposals(project=project, limit=True)
    with pytest.raises(InvalidInput):
        service.proposals(project=None, niche="!!!")


def test_replaces_clears_when_target_rule_is_retired_or_forgotten(project):
    existing = service.remember(
        project=project, niche=None, type="preference", origin="user",
        subject="cache-ttl", content="Cache static assets for 1 hour.",
    )
    service.remember(
        project=project, niche=None, type="preference", origin="agent",
        subject="cache-ttl", content="Cache static assets for 24 hours.",
    )
    assert service.proposals(project=project).groups[0].agents[0].items[0].replaces.item == existing.item
    service.update(existing.item, project=project, status="retired", origin="user")
    assert service.proposals(project=project).groups[0].agents[0].items[0].replaces is None


def test_decline_with_omitted_origin_sets_user_and_blocks_agent_resurrection(project):
    """MCP update / HTTP /v1/update omit origin (None). Declining a proposal there must
    still mark origin='user' so an agent cannot resurrect it; an agent retiring its own
    proposal must not write a user decline_proposal audit row."""
    with identity.acting_as(identity.Caller(actor="k1", client="claude-code", agent="bot")):
        prop = service.remember(
            project=project, niche=None, type="preference", origin="agent",
            subject="greet", content="Start replies with a joke.",
        )
    declined = service.update(prop.item, project=project, status="retired", actor="owner")
    assert declined.status.value == "updated"
    head = service.get_items([prop.item], project=project).items[0]
    assert (head.status, head.origin) == ("retired", "user")

    with identity.acting_as(identity.Caller(actor="k1", client="claude-code", agent="bot")):
        res = service.update(prop.item, project=project, status="proposed", origin="agent")
        assert res.status.value == "rejected"
        # Agent retiring its own proposal is NOT audited as a user decline_proposal
        own = service.remember(
            project=project, niche=None, type="preference", origin="agent",
            subject="temp-prop", content="Use short bullet points in internal notes.",
        )
        withdrawn = service.update(own.item, project=project, status="retired", origin="agent")
        assert withdrawn.status.value == "updated"
    assert fetch_all("SELECT action FROM fg_audit_log WHERE memory_id = %s", (withdrawn.id,)) == []


def test_confirming_proposal_beside_retired_rule_reuses_key_and_avoids_clash(project):
    """Confirming a separate proposal created beside a user-retired rule cleanly replaces
    and reopens that item (keeping its key and number) instead of rejecting with a key
    clash or leaving the confirmed rule permanently unkeyed."""
    prop1 = service.remember(
        project=project, niche=None, type="preference", origin="agent",
        subject="tone-key", content="Use casual slang in every customer reply.",
    )
    service.update(prop1.item, project=project, status="retired", origin="user")

    # Agent writes a genuinely different wording for the same key -> separate proposal
    prop2 = service.remember(
        project=project, niche=None, type="preference", origin="agent",
        subject="tone-key", content="Keep customer replies clear and concise.",
    )
    assert prop2.status.value == "stored" and prop2.item != prop1.item
    # Digest does NOT claim "replaces #1" because #1 is retired (not active)
    items_in_digest = [i for g in service.proposals(project=project).groups
                       for a in g.agents for i in a.items]
    assert items_in_digest[0].replaces is None

    # User confirming prop2 via update(status='active') merges into prop1, keeping tone-key!
    confirmed = service.update(prop2.item, project=project, status="active", origin="user")
    assert confirmed.status.value == "updated" and confirmed.item == prop1.item
    head = service.get_items([prop1.item], project=project).items[0]
    assert (head.status, head.key, head.summary) == (
        "active", "tone-key", "Keep customer replies clear and concise."
    )

    # Also test restating via remember(origin='user') with the key (same scope)
    service.update(prop1.item, project=project, status="retired", origin="user")
    prop3 = service.remember(
        project=project, niche=None, type="preference", origin="agent",
        subject="tone-key", content="Keep customer replies brief and direct.",
    )
    assert prop3.status.value == "stored" and prop3.item != prop1.item
    restated = service.remember(
        project=project, niche=None, type="preference", origin="user",
        subject="tone-key", content="Keep customer replies brief and direct.",
    )
    assert restated.status.value == "updated" and restated.item == prop1.item
    assert service.get_items([prop1.item], project=project).items[0].status == "active"


def test_agent_cannot_merge_away_or_metadata_mutate_user_rule(project):
    """An agent must never merge away a user-active or user-retired rule via merged_into,
    nor mutate metadata/fields on a user-retired rule."""
    active_rule = service.remember(
        project=project, niche=None, type="preference", origin="user",
        subject="r1", content="Always verify backups after deploy.",
    )
    other_rule = service.remember(
        project=project, niche=None, type="preference", origin="user",
        subject="r2", content="Keep deploy logs for 30 days.",
    )
    retired_rule = service.remember(
        project=project, niche=None, type="preference", origin="agent",
        subject="r3", content="Skip staging tests on Fridays.",
    )
    service.update(retired_rule.item, project=project, status="retired", origin="user")

    for target in (active_rule.item, retired_rule.item):
        res = service.update(target, project=project, merged_into=other_rule.item, origin="agent")
        assert res.status.value == "rejected", (target, res)

    meta_attempt = service.update(
        retired_rule.item, project=project, metadata={"injected": "yes"}, origin="agent"
    )
    assert meta_attempt.status.value == "rejected"


def test_agent_proposal_colliding_with_retired_hash_plus_body_rejects_cleanly_not_conflict(project):
    """Re-proposing the exact wording of a declined rule from a narrower department with
    extra body/metadata must return a clean rejection rather than 6 retries + Conflict (409)."""
    service.create_niche(project, "support")
    service.remember(
        project=project, niche=None, type="preference", origin="user",
        subject="style", content="Write formal prose.",
    )
    prop = service.remember(
        project=project, niche="support", type="preference", origin="agent",
        subject="style", content="Write casual prose.",
    )
    service.update(prop.item, project=project, status="retired", origin="user")

    res = service.remember(
        project=project, niche="support", type="preference", origin="agent",
        subject="style", content="Write casual prose.", body="Agent adding a reason.",
    )
    assert res.status.value == "rejected" and "retired" in res.reason.lower()


def test_replaces_agrees_with_proposed_against_when_newer_relates_target_is_forgotten(project):
    """If a proposal's latest relates link points to a forgotten item while an older link
    points to an active rule, both _proposed_against and proposals().replaces must agree
    (no false 'replaces' promise)."""
    r1 = service.remember(project=project, niche=None, type="preference", origin="user",
                          subject="a", content="Rule alpha stays active.")
    r2 = service.remember(project=project, niche=None, type="preference", origin="user",
                          subject="b", content="Rule beta will be forgotten.")
    prop = service.remember(project=project, niche=None, type="preference", origin="agent",
                            subject="a", content="Rule alpha proposed replacement.")
    # Add a newer relates link to r2, then forget r2
    with get_store().write() as w:
        proj_id = w.project(project)["id"]
        w.add_link(proj_id, int(prop.item[1:]), int(r2.item[1:]), "relates", "test")
    # Ensure the newer link has strictly later created_at so link_target picks r2
    future_ts = service.proposals(project=project).as_of + timedelta(seconds=5)
    with tx() as cur:
        cur.execute(
            "UPDATE fg_links SET created_at = %s WHERE from_item = %s AND to_item = %s "
            "AND kind = 'relates'",
            (future_ts, int(prop.item[1:]), int(r2.item[1:])),
        )
    service.forget(r2.item, project=project)
    assert r1.item  # r1 is still live & active, but NOT the latest relates target
    digest = service.proposals(project=project)
    item = [i for g in digest.groups for a in g.agents for i in a.items if i.id == prop.id][0]
    assert item.replaces is None


def test_proposals_always_populates_subject_and_recent_proposed_and_handles_blank_cli_project(project):
    d = service.remember(
        project=project, niche=None, type="decision", origin="user",
        subject="db-choice", content="Use Postgres for hosted deployments.",
    )
    prop_old = service.remember(
        project=project, niche=None, type="preference", origin="agent",
        subject="old-p", content="Keep PR titles under 70 chars.",
    )
    prop_new = service.remember(
        project=project, niche=None, type="preference", origin="agent",
        subject="new-p", content="Link issue numbers in commit messages.",
    )
    _backdate(prop_old.id, days=10)
    digest_all = service.proposals(project=project, since="all")
    assert digest_all.recent_proposed == 1
    assert digest_all.all_proposed == 2
    dec = [x for x in digest_all.decisions if x.id == d.id][0]
    assert dec.subject == "db-choice" and dec.body is None
    assert prop_new.id in {i.id for g in digest_all.groups for a in g.agents for i in a.items}

    # Blank CLI project "" means all projects (consistent with service & HTTP API)
    out = _cli("proposals", "", "--json")
    assert json.loads(out)["project"] is None


def test_archived_explicit_project_returns_empty_proposals_consistent_with_counts(project):
    from datetime import datetime, timezone

    service.remember(
        project=project, niche=None, type="preference", origin="agent",
        subject="arch-p", content="Keep changelogs sorted newest-first.",
    )
    with tx() as cur:
        cur.execute("UPDATE fg_projects SET archived_at = %s WHERE slug = %s",
                    (datetime.now(timezone.utc), project))
    digest = service.proposals(project=project, since="all")
    counts = service.proposal_counts(project=project)
    assert digest.total_proposed == 0
    assert digest.all_proposed == 0
    assert digest.recent_proposed == 0
    assert counts == {"total": 0, "recent": 0}


