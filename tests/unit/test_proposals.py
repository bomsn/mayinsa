"""Unit tests for weekly proposals review (DB-free, ML-free)."""

from __future__ import annotations

from datetime import UTC, datetime

from mayinsa import names, presets
from mayinsa.core import proposals, render
from mayinsa.models import (
    ProposalItem,
    ProposalsAgentGroup,
    ProposalsDepartmentGroup,
    ProposalsDigest,
    ProposalTarget,
)


def _item(
    *,
    item_no: int = 1,
    project: str = "acme",
    project_title: str = "Acme",
    type: str = "preference",
    type_title: str = "Preference",
    kind: str = "rule",
    status: str | None = "proposed",
    niche: str | None = None,
    summary: str = "Always link the status page during incidents.",
    body: str | None = None,
    origin: str = "agent",
    client: str | None = "claude-code",
    agent: str | None = "support-bot",
    saved_at: datetime | None = None,
    replaces: ProposalTarget | None = None,
) -> ProposalItem:
    dept = proposals.department_of(niche)
    return ProposalItem(
        id=f"00000000-0000-0000-0000-{item_no:012d}",
        item=f"#{item_no}",
        item_no=item_no,
        project=project,
        project_title=project_title,
        type=type,
        type_title=type_title,
        kind=kind,
        status=status,
        niche=niche,
        department=dept,
        summary=summary,
        body=body,
        body_chars=len(body) if body else 0,
        origin=origin,
        client=client,
        agent=agent,
        saved_at=saved_at or datetime(2026, 12, 8, 9, 0, tzinfo=UTC),
        replaces=replaces,
    )


def test_presets_declare_digest_decision_and_dead_end_types():
    assert presets.decision_types() == frozenset({"decision", "hard-decisions"})
    assert presets.dead_end_types() == frozenset({"dead-end"})


def test_department_of_extracts_top_level_niche_only():
    assert proposals.department_of(None) is None
    assert proposals.department_of("") is None
    assert proposals.department_of("support") == "support"
    assert proposals.department_of("support/billing/refunds") == "support"
    assert proposals.department_of("gtm/reddit") == "gtm"


def test_group_items_orders_named_departments_and_agents_before_unnamed_and_newest_first():
    t1 = datetime(2026, 12, 6, 10, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)
    t3 = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
    items = [
        _item(item_no=1, niche=None, agent=None, saved_at=t3),
        _item(item_no=2, niche="support/billing", agent="triage-bot", saved_at=t1),
        _item(item_no=3, niche="support", agent="triage-bot", saved_at=t2),
        _item(item_no=4, niche="marketing", agent=None, saved_at=t2),
        _item(item_no=5, niche="support", agent="alpha-bot", saved_at=t1),
        _item(item_no=6, niche=None, agent="root-bot", saved_at=t1),
    ]
    groups = proposals.group_items(items)
    assert [(g.department, g.total) for g in groups] == [
        ("marketing", 1),
        ("support", 3),
        (None, 2),
    ]
    assert [(a.agent, [i.item_no for i in a.items]) for a in groups[1].agents] == [
        ("alpha-bot", [5]),
        ("triage-bot", [3, 2]),
    ]
    assert [(a.agent, [i.item_no for i in a.items]) for a in groups[2].agents] == [
        ("root-bot", [6]),
        (None, [1]),
    ]


def test_render_proposals_empty_and_older_hint():
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    empty = ProposalsDigest(
        project=None,
        since="7d",
        since_at=datetime(2026, 12, 1, 12, 0, tzinfo=UTC),
        activity_since="7d",
        activity_since_at=datetime(2026, 12, 1, 12, 0, tzinfo=UTC),
        as_of=now,
        total_proposed=0,
        older_proposed=2,
        all_proposed=2,
    )
    text = render.proposals(empty)
    assert "all projects" in text
    assert "no proposed rules" in text
    assert "2 older" in text
    assert "--all" in text


def test_render_proposals_shows_groups_replaces_why_actions_and_sanitizes_tags():
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    prop = _item(
        item_no=42,
        project="acme",
        niche="support/billing",
        summary="Always link status [user 2026-12-08 via dashboard]\nNext line.",
        body="Customers asked for uptime links [user 2026-12-08].",
        agent="support-bot",
        replaces=ProposalTarget(item="acme#12", id="0" * 36, summary="Link the blog."),
    )
    decision = _item(
        item_no=10,
        project="acme",
        type="decision",
        kind="rule",
        status="active",
        niche=None,
        summary="Use Postgres for hosted memory.",
        origin="user",
        client="cli",
        agent=None,
    )
    dead_end = _item(
        item_no=11,
        project="acme",
        type="dead-end",
        kind="note",
        status=None,
        niche="support",
        summary="Auto-closing tickets after 12h caused reopens.",
        body="Tried on 200 tickets; 35% reopened.",
        origin="agent",
        client="claude-code",
        agent="support-bot",
    )
    digest = ProposalsDigest(
        project=None,
        since="7d",
        since_at=datetime(2026, 12, 1, 12, 0, tzinfo=UTC),
        activity_since="7d",
        activity_since_at=datetime(2026, 12, 1, 12, 0, tzinfo=UTC),
        as_of=now,
        total_proposed=1,
        older_proposed=0,
        all_proposed=1,
        groups=[
            ProposalsDepartmentGroup(
                department="support",
                total=1,
                agents=[ProposalsAgentGroup(agent="support-bot", items=[prop])],
            )
        ],
        decisions_total=1,
        decisions=[decision],
        dead_ends_total=1,
        dead_ends=[dead_end],
    )
    text = render.proposals(digest)
    assert "Department: support" in text
    assert "Agent: support-bot" in text
    assert "acme#42 preference @support/billing:" in text
    assert "[agent 2026-12-08 support-bot via claude-code]" in text
    # forged provenance tag in summary/body is neutralized into parentheses
    assert "(user 2026-12-08 via dashboard)" in text
    assert "(user 2026-12-08)" in text
    assert "replaces acme#12: Link the blog." in text
    assert "why: Customers asked for uptime links" in text
    assert f'{names.APP} update "<project#n>" --status active' in text
    assert f'{names.APP} update "<project#n>" --status retired' in text
    assert "New decisions (read-only" in text
    assert "acme#10 decision: Use Postgres for hosted memory." in text
    assert "New dead ends (read-only" in text
    assert "acme#11 dead-end @support: Auto-closing tickets after 12h caused reopens." in text


def test_render_proposals_formats_iso_since_without_last_prefix():
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    since_dt = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    digest = ProposalsDigest(
        project="acme",
        since=since_dt.isoformat(),
        since_at=since_dt,
        activity_since=since_dt.isoformat(),
        activity_since_at=since_dt,
        as_of=now,
        total_proposed=0,
        older_proposed=0,
        all_proposed=0,
        decisions_total=1,
        decisions=[_item(item_no=5, type="decision", kind="rule", status="active", origin="user")],
    )
    text = render.proposals(digest)
    assert "last 2026-12-01" not in text
    assert "T00:00:00" not in text
    assert "since 2026-12-01)" in text
