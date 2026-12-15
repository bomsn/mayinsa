"""Weekly proposals review: proposed rules grouped by department then agent, plus
read-only recent decisions and dead ends.

Read-only over the shared Store protocol (``get_store().snapshot()``), so the hosted
dashboard and the local CLI behave identically on Postgres and SQLite. Nothing blocks
on this view: agent-proposed rules stay out of packs until put in force through the
same ``update(status='active')`` / ``_confirm_proposal`` path or declined to ``retired``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from .. import presets
from ..models import (
    ProposalItem,
    ProposalsAgentGroup,
    ProposalsDepartmentGroup,
    ProposalsDigest,
    ProposalTarget,
)
from ..store import ItemScope, ReadTx, Row, get_store
from . import hygiene, items, kinds, refs, render, taxonomy
from .errors import InvalidInput

DEFAULT_SINCE = "7d"
MAX_DIGEST_ITEMS = 200
MAX_LIMIT = 500
_EPOCH = datetime(1, 1, 1, tzinfo=UTC)


def department_of(niche: str | None) -> str | None:
    """Top-level niche segment (a department), or None for project-wide entries."""
    if not niche or not niche.strip():
        return None
    head = niche.strip().split("/", 1)[0].strip()
    return head or None


def _item_sort_key(item: ProposalItem) -> tuple:
    return (-items._us(item.saved_at), item.project, -item.item_no)


def _raw_sort_key(entry: tuple[Row, dict[str, tuple[str, str]], Row]) -> tuple:
    proj, _, row = entry
    return (-items._us(row["saved_at"]), proj["slug"], -row["item_no"])


def group_items(entries: list[ProposalItem]) -> list[ProposalsDepartmentGroup]:
    """Group items by department (named alphabetically, then project-wide) then agent
    (named alphabetically, then unnamed), newest first within each group."""
    by_dept: dict[str | None, dict[str | None, list[ProposalItem]]] = {}
    for entry in entries:
        by_dept.setdefault(entry.department, {}).setdefault(entry.agent, []).append(entry)

    def _name_key(name: str | None) -> tuple[int, str]:
        return (1, "") if name is None else (0, name)

    groups: list[ProposalsDepartmentGroup] = []
    for dept in sorted(by_dept, key=_name_key):
        agents_map = by_dept[dept]
        agent_groups = [
            ProposalsAgentGroup(
                agent=agent,
                items=sorted(agents_map[agent], key=_item_sort_key),
            )
            for agent in sorted(agents_map, key=_name_key)
        ]
        total = sum(len(a.items) for a in agent_groups)
        groups.append(ProposalsDepartmentGroup(department=dept, total=total, agents=agent_groups))
    return groups


def _default_cutoff(now: datetime) -> datetime:
    _, delta = items._parse_since(DEFAULT_SINCE)
    assert isinstance(delta, timedelta)
    return now - delta


def _parse_window(since: str | None, now: datetime) -> tuple[str, datetime | None, str, datetime]:
    """Resolve ``since`` against ``now`` (the store's clock).

    Returns ``(since_spec, since_at, activity_spec, activity_at)``. When ``since='all'``,
    proposed rules are unbounded while read-only decisions and dead ends stay scoped to
    ``DEFAULT_SINCE`` (7 days) so opening all pending proposals never dumps historical
    decision archives.
    """
    raw = hygiene.given(since)
    if raw is None:
        raw = DEFAULT_SINCE
    if raw.strip().lower() == "all":
        return "all", None, DEFAULT_SINCE, _default_cutoff(now)
    parsed = items._parse_since(raw)
    assert parsed is not None
    spec, target = parsed
    if isinstance(target, timedelta):
        try:
            cutoff = now - target
        except OverflowError as e:
            raise InvalidInput(f"since {since!r} is out of range") from e
    else:
        cutoff = target
    return spec, cutoff, spec, cutoff


def _tally_count(tx: ReadTx, scope: ItemScope) -> int:
    if not scope.type_ids:
        return 0
    return sum(int(r["n"]) for r in tx.item_tally(scope, None))


def _fetch_rows(tx: ReadTx, scope: ItemScope, *, limit: int) -> list[Row]:
    """Fetch up to ``limit`` live rows matching ``scope`` in SQL, newest-saved first
    (``saved``, never ``touched``, so dedup bumps never crowd out newer entries)."""
    if not scope.type_ids or limit <= 0:
        return []
    return tx.item_rows(
        scope, changed=True, began=_EPOCH,
        order=[("saved", True), ("item_no", True)],
        after=None, field=None, limit=limit,
    )


def _replaces_map(tx: ReadTx, project_id: str, project_slug: str,
                  rows: list[tuple[Row, dict[str, tuple[str, str]]]],
                  *, qualify: bool) -> dict[int, ProposalTarget]:
    """Batch-resolve active rules each proposal sits beside, matching
    ``memories._proposed_against`` (exact ``link_target`` semantics: latest ``relates``
    link regardless of liveness, lowest ``to_item`` on tie, then requiring active status)."""
    if not rows:
        return {}
    item_nos = [row["item_no"] for row, _ in rows]
    type_by_item = {row["item_no"]: type_titles.get(row["type"], ("", ""))[0]
                    for row, type_titles in rows}
    outgoing: dict[int, list[Row]] = {}
    for link in tx.links_of(project_id, item_nos):
        if link["kind"] == "relates" and link["from_item"] in type_by_item:
            outgoing.setdefault(link["from_item"], []).append(link)
    if not outgoing:
        return {}

    target_by_from: dict[int, int] = {}
    for from_no, links in outgoing.items():
        if len(links) == 1:
            if links[0]["to_live"]:
                target_by_from[from_no] = links[0]["to_item"]
        else:
            # Multiple relates links: defer to link_target so dead newer links and equal-
            # timestamp tie-breaking agree 100% with memories._proposed_against.
            chosen = tx.link_target(project_id, from_no, "relates")
            if chosen is not None:
                target_by_from[from_no] = chosen
    if not target_by_from:
        return {}

    heads = tx.item_heads(project_id, sorted(set(target_by_from.values())))
    targets: dict[int, ProposalTarget] = {}
    for from_no, to_no in target_by_from.items():
        rule = heads.get(to_no)
        if rule and rule["type_id"] == type_by_item[from_no] and rule["status"] == "active":
            targets[from_no] = ProposalTarget(
                item=refs.render(rule["item_no"], project_slug if qualify else None),
                id=rule["id"],
                summary=rule["content"],
            )
    return targets


def _hydrate_section(
    tx: ReadTx,
    raw_entries: list[tuple[Row, dict[str, tuple[str, str]], Row]],
    *,
    limit: int,
    include_replaces: bool,
    qualify: bool,
) -> list[ProposalItem]:
    """Globally order and cap to ``limit`` BEFORE batch-hydrating heads/links per project,
    keeping snapshot query count O(projects) instead of O(items)."""
    raw_entries.sort(key=_raw_sort_key)
    kept = raw_entries[:limit]
    if not kept:
        return []

    by_project: dict[str, tuple[str, list[tuple[Row, dict[str, tuple[str, str]]]]]] = {}
    for proj, type_titles, row in kept:
        by_project.setdefault(proj["id"], (proj["slug"], []))[1].append((row, type_titles))

    heads_by_project: dict[str, dict[int, Row]] = {}
    replaces_by_key: dict[tuple[str, int], ProposalTarget] = {}
    for pid, (pslug, proj_rows) in by_project.items():
        heads_by_project[pid] = tx.item_heads(pid, [row["item_no"] for row, _ in proj_rows])
        if include_replaces:
            for item_no, target in _replaces_map(tx, pid, pslug, proj_rows, qualify=qualify).items():
                replaces_by_key[(pid, item_no)] = target

    out: list[ProposalItem] = []
    for proj, type_titles, row in kept:
        pid = proj["id"]
        pslug = proj["slug"]
        ptitle = proj.get("title") or pslug
        _, type_title = type_titles.get(row["type"], ("", row["type"]))
        head = heads_by_project[pid].get(row["item_no"])
        body = head["body"] if head else None
        subject = head["subject"] if head else None
        niche = row["niche"]
        out.append(ProposalItem(
            id=row["id"],
            item=refs.render(row["item_no"]),
            item_no=row["item_no"],
            project=pslug,
            project_title=ptitle,
            type=row["type"],
            type_title=type_title,
            kind=row["kind"],
            status=row["status"],
            niche=niche,
            department=department_of(niche),
            summary=row["content"],
            body=body,
            body_chars=len(body) if body else (row["body_chars"] or 0),
            subject=subject,
            origin=row["origin"],
            client=render.client_label(row.get("client")),
            agent=render.agent_label(row.get("agent")),
            saved_at=row["saved_at"],
            replaces=replaces_by_key.get((pid, row["item_no"])),
        ))
    return out


def _target_projects(tx: ReadTx, project: str | None) -> tuple[list[Row], str | None]:
    project = hygiene.given(project)
    if project is not None:
        row = taxonomy.require_project_row(tx, project)
        return ([] if row.get("archived_at") is not None else [row]), row["slug"]
    return sorted(
        (p for p in tx.all_projects() if p["archived_at"] is None),
        key=lambda p: p["slug"],
    ), None


def _resolve_niche_filter(tx: ReadTx, project_id: str, niche_arg: str | None,
                          *, single_project: bool) -> tuple[list[str] | None, bool]:
    """Return ``(niche_ids, root_only)``. Empty ``niche_ids`` means no matches in this project."""
    if niche_arg is None:
        return None, False
    if niche_arg == taxonomy.PROJECT_WIDE:
        return None, True
    if single_project:
        row = taxonomy.require_niche_row(tx, project_id, niche_arg)
        return tx.niche_subtree_ids(project_id, row["slug"]), False
    path = taxonomy.slugify_path(niche_arg)
    return tx.niche_subtree_ids(project_id, path), False


def proposals(
    *,
    project: str | None = None,
    niche: str | None = None,
    agent: str | None = None,
    since: str | None = DEFAULT_SINCE,
    limit: int = MAX_DIGEST_ITEMS,
) -> ProposalsDigest:
    """Build the weekly proposals digest across one project or all live projects."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
        raise InvalidInput(f"limit must be 1..{MAX_LIMIT}, got {limit}")
    niche_raw = hygiene.given(niche)
    niche_arg = niche_raw.strip() if niche_raw is not None else None
    if niche_arg is not None and niche_arg != taxonomy.PROJECT_WIDE:
        # Validate path syntax upfront so malformed niches fail even on an empty store.
        taxonomy.slugify_path(niche_arg)
    agent_raw = hygiene.given(agent)
    agent_slug = taxonomy.slugify_agent(agent_raw) if agent_raw is not None else None
    decision_slugs = presets.decision_types()
    dead_end_slugs = presets.dead_end_types()
    readonly_exclude = [*kinds.FINISHED_STATUSES, "proposed"]

    with get_store().snapshot() as tx:
        now = tx.now()
        since_spec, since_at, act_spec, act_at = _parse_window(since, now)
        proj_rows, single_slug = _target_projects(tx, project)
        single_project = single_slug is not None
        qualify = not single_project

        total_proposed = 0
        all_proposed = 0
        decisions_total = 0
        dead_ends_total = 0

        raw_proposed: list[tuple[Row, dict[str, tuple[str, str]], Row]] = []
        raw_decisions: list[tuple[Row, dict[str, tuple[str, str]], Row]] = []
        raw_dead_ends: list[tuple[Row, dict[str, tuple[str, str]], Row]] = []

        for proj in proj_rows:
            pid = proj["id"]
            niche_ids, root_only = _resolve_niche_filter(
                tx, pid, niche_arg, single_project=single_project)
            if niche_ids is not None and not niche_ids:
                continue

            live_types = [t for t in tx.type_rows(pid) if t["archived_at"] is None]
            type_titles = {t["slug"]: (t["id"], t.get("title") or t["slug"]) for t in live_types}
            rule_type_ids = [t["id"] for t in live_types if t["kind"] == "rule"]
            dec_type_ids = [t["id"] for t in live_types if t["slug"] in decision_slugs]
            de_type_ids = [t["id"] for t in live_types if t["slug"] in dead_end_slugs]

            if rule_type_ids:
                all_scope = ItemScope(
                    project_id=pid, type_ids=rule_type_ids, niche_ids=niche_ids,
                    statuses=["proposed"], agent=agent_slug, since=None, root_only=root_only,
                )
                proj_all = _tally_count(tx, all_scope)
                all_proposed += proj_all
                if proj_all > 0:
                    if since_at is None:
                        proj_win = proj_all
                        win_scope = all_scope
                    else:
                        win_scope = ItemScope(
                            project_id=pid, type_ids=rule_type_ids, niche_ids=niche_ids,
                            statuses=["proposed"], agent=agent_slug, since=since_at,
                            root_only=root_only,
                        )
                        proj_win = _tally_count(tx, win_scope)
                    total_proposed += proj_win
                    if proj_win > 0:
                        for row in _fetch_rows(tx, win_scope, limit=min(limit, proj_win)):
                            raw_proposed.append((proj, type_titles, row))

            if dec_type_ids:
                # Proposed rules belong only in the actionable section; finished statuses
                # (done/dropped/retired) are excluded. Statusless note-kind types pass.
                dec_scope = ItemScope(
                    project_id=pid, type_ids=dec_type_ids, niche_ids=niche_ids,
                    not_statuses=readonly_exclude, agent=agent_slug, since=act_at,
                    root_only=root_only,
                )
                proj_dec = _tally_count(tx, dec_scope)
                decisions_total += proj_dec
                if proj_dec > 0:
                    for row in _fetch_rows(tx, dec_scope, limit=min(limit, proj_dec)):
                        raw_decisions.append((proj, type_titles, row))

            if de_type_ids:
                de_scope = ItemScope(
                    project_id=pid, type_ids=de_type_ids, niche_ids=niche_ids,
                    not_statuses=readonly_exclude, agent=agent_slug, since=act_at,
                    root_only=root_only,
                )
                proj_de = _tally_count(tx, de_scope)
                dead_ends_total += proj_de
                if proj_de > 0:
                    for row in _fetch_rows(tx, de_scope, limit=min(limit, proj_de)):
                        raw_dead_ends.append((proj, type_titles, row))

        if since_spec == DEFAULT_SINCE:
            recent_proposed = total_proposed
        elif single_project and not proj_rows:
            recent_proposed = 0
        elif niche_arg is None and agent_slug is None:
            _, recent_proposed = tx.proposal_counts(
                _default_cutoff(now),
                project_id=proj_rows[0]["id"] if single_project else None,
            )
        else:
            seven_days_ago = _default_cutoff(now)
            recent_proposed = 0
            for proj in proj_rows:
                pid = proj["id"]
                niche_ids, root_only = _resolve_niche_filter(
                    tx, pid, niche_arg, single_project=single_project)
                if niche_ids is not None and not niche_ids:
                    continue
                rule_type_ids = [
                    t["id"] for t in tx.type_rows(pid)
                    if t["archived_at"] is None and t["kind"] == "rule"
                ]
                if rule_type_ids:
                    recent_proposed += _tally_count(
                        tx,
                        ItemScope(
                            project_id=pid, type_ids=rule_type_ids, niche_ids=niche_ids,
                            statuses=["proposed"], agent=agent_slug, since=seven_days_ago,
                            root_only=root_only,
                        ),
                    )

        proposed_shown = _hydrate_section(
            tx, raw_proposed, limit=limit, include_replaces=True, qualify=qualify)
        decisions_shown = _hydrate_section(
            tx, raw_decisions, limit=limit, include_replaces=False, qualify=qualify)
        dead_ends_shown = _hydrate_section(
            tx, raw_dead_ends, limit=limit, include_replaces=False, qualify=qualify)

    return ProposalsDigest(
        project=single_slug,
        since=since_spec,
        since_at=since_at,
        activity_since=act_spec,
        activity_since_at=act_at,
        as_of=now,
        total_proposed=total_proposed,
        recent_proposed=recent_proposed,
        older_proposed=max(0, all_proposed - total_proposed),
        all_proposed=all_proposed,
        proposed_truncated=total_proposed > len(proposed_shown),
        groups=group_items(proposed_shown),
        decisions_total=decisions_total,
        decisions_truncated=decisions_total > len(decisions_shown),
        decisions=decisions_shown,
        dead_ends_total=dead_ends_total,
        dead_ends_truncated=dead_ends_total > len(dead_ends_shown),
        dead_ends=dead_ends_shown,
    )


def proposal_counts(*, project: str | None = None, since: str = DEFAULT_SINCE) -> dict[str, int]:
    """Single-query count of open proposed rules (``total`` overall and ``recent`` in
    ``since``) for the dashboard sidebar and home banner."""
    with get_store().read() as tx:
        now = tx.now()
        _, since_at, _, _ = _parse_window(since, now)
        proj = hygiene.given(project)
        project_id = taxonomy.require_project_row(tx, proj)["id"] if proj is not None else None
        total, recent = tx.proposal_counts(since_at, project_id=project_id)
    return {"total": total, "recent": recent}
