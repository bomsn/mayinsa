"""Shared coordination board: atomic leases, stages, and capped trails over fg_board.

Mayinsa is a shared whiteboard every vendor reads and writes through the same memory calls,
not an orchestrator or scheduler. Coordination state lives in its own mutable fg_* tables
(fg_board, fg_board_trail), never as fg_memories item versions, so heartbeats and stage
changes never flood memory history, dedup, or search.

All decisions live here over get_store(); Postgres and SQLite behave identically.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from .. import identity, presets
from ..models import BoardActionResult, BoardItem, BoardTrailEntry, BoardView, WriteNote
from ..names import APP
from ..store import ReadTx, Row, WriteTx, get_store
from . import hygiene, refs, render, taxonomy
from .errors import Conflict, InvalidInput

logger = logging.getLogger(APP)
_renew_failed_logged = False

STAGES = ("open", "in_progress", "blocked", "done", "dropped")
ACTIVE_STAGES = frozenset({"in_progress", "blocked"})
FINISHED_STAGES = frozenset({"done", "dropped"})

DEFAULT_LEASE_MINUTES = 30
MIN_LEASE_MINUTES = 1
MAX_LEASE_MINUTES = 480
TRAIL_MAX = 10
NOTE_MAX_CHARS = 240
RENEW_INTERVAL_SECONDS = 60

# Independent pack section caps: board lines never share rules' caps or records' token budget.
PACK_MAX_ITEMS = 10
PACK_MAX_CHARS = 1500


def format_duration(seconds: int) -> str:
    """Compact human duration for lease freshness and staleness ('<1m', '45m', '2h 15m')."""
    secs = max(0, int(seconds))
    if secs < 60:
        return "<1m"
    mins = secs // 60
    if mins < 60:
        return f"{mins}m"
    hours, rem_mins = divmod(mins, 60)
    if hours < 24:
        return f"{hours}h {rem_mins}m" if rem_mins else f"{hours}h"
    days, rem_hours = divmod(hours, 24)
    return f"{days}d {rem_hours}h" if rem_hours else f"{days}d"


def normalize_stage(value: str | None, *, allow_active: bool = False) -> str | None:
    raw = hygiene.given(value)
    if raw is None:
        return None
    clean = raw.strip().lower().replace("-", "_").replace(" ", "_")
    allowed = (*STAGES, "active") if allow_active else STAGES
    if clean not in allowed:
        opts = ", ".join(allowed)
        raise InvalidInput(f"unknown board stage {value!r}; one of: {opts}")
    return clean


def normalize_claimed_by(value: str | None) -> str | None:
    raw = hygiene.given(value)
    if raw is None:
        return None
    low = raw.strip().lower()
    if low in ("stale", "any"):
        return low
    return taxonomy.slugify_agent(raw)


def _caller() -> tuple[str | None, str | None, str | None, str, bool]:
    """(agent, actor, client, origin, is_owner) strictly from the server-side caller context.

    Only direct owner sign-ins (dashboard, CLI without --agent) or in-process calls with no
    external caller hold owner authority. Unnamed external MCP/OAuth/HTTP agents have
    agent=None and client not in (dashboard, cli), so they are agent-origin and never bypass
    another agent's claim guard.
    """
    caller = identity.current()
    agent = caller.agent if caller else None
    actor = caller.actor if caller else None
    client = caller.client if caller else None
    is_owner = (
        caller is None
        or (agent is None and client in (render.DASHBOARD_CLIENT, render.CLI_CLIENT))
    )
    origin = "user" if is_owner else "agent"
    return agent, actor, client, origin, is_owner


def _clean_note(value: str | None, *, required: bool = False) -> str | None:
    raw = hygiene.given(value)
    if raw is None:
        if required:
            raise InvalidInput("note is required and cannot be blank")
        return None
    if "\x00" in raw:
        raise InvalidInput("note may not contain NUL bytes")
    if hygiene.has_control_chars(raw):
        raise InvalidInput("note may not contain control characters")
    text = " ".join(hygiene.strip_invisible(raw).split())
    if not text:
        if required:
            raise InvalidInput("note is required and cannot be blank")
        return None
    if len(text) > NOTE_MAX_CHARS:
        raise InvalidInput(f"board note is {len(text)} chars (max {NOTE_MAX_CHARS}); "
                           "keep whiteboard notes brief and save long rationale with remember()")
    if hygiene.has_secret(text):
        raise InvalidInput("board note refused: looks like a secret or credential (never put secrets on the board)")
    return text


def _lease_seconds(ttl_minutes: int | None) -> int:
    if ttl_minutes is None:
        return DEFAULT_LEASE_MINUTES * 60
    if isinstance(ttl_minutes, bool) or not isinstance(ttl_minutes, int):
        raise InvalidInput(f"ttl_minutes must be a whole number ({MIN_LEASE_MINUTES}..{MAX_LEASE_MINUTES})")
    if not MIN_LEASE_MINUTES <= ttl_minutes <= MAX_LEASE_MINUTES:
        raise InvalidInput(f"ttl_minutes must be {MIN_LEASE_MINUTES}..{MAX_LEASE_MINUTES}, got {ttl_minutes}")
    return ttl_minutes * 60


def _lease_state(row: Row, now: datetime) -> tuple[bool, int | None, int | None]:
    """(stale, stale_for_seconds, remaining_seconds) on the store's clock."""
    if not row.get("holder") or not row.get("lease_expires_at"):
        return False, None, None
    expires: datetime = row["lease_expires_at"]
    if expires <= now:
        anchor = row.get("heartbeat_at") or row.get("claimed_at") or expires
        elapsed = max(1, int((now - anchor).total_seconds()))
        return True, elapsed, 0
    remaining = max(1, int((expires - now).total_seconds()))
    return False, None, remaining


def _trail_model(r: Row) -> BoardTrailEntry:
    return BoardTrailEntry(
        id=r["id"],
        action=r["action"],
        stage=r.get("stage"),
        blocked_on=r.get("blocked_on"),
        agent=r.get("agent"),
        client=r.get("client"),
        origin=r["origin"],
        summary=r["summary"],
        at=r["at"],
    )


def build_board_item(row: Row, project_slug: str, now: datetime, *,
                     trail_rows: list[Row] | None = None,
                     qualified: bool = False) -> BoardItem:
    stale, stale_for, remaining = _lease_state(row, now)
    label = refs.render(row["item_no"], project_slug if qualified else None)
    # Chronological order (oldest -> newest) reads naturally as a trail log.
    trail = [_trail_model(r) for r in reversed(trail_rows or [])]
    return BoardItem(
        item=label,
        item_no=row["item_no"],
        memory_id=row["memory_id"],
        project=project_slug,
        type=row["item_type"],
        kind=row["item_kind"],
        niche=row.get("niche"),
        text=row["item_content"],
        item_status=row.get("item_status"),
        stage=row["stage"],
        blocked_on=row.get("blocked_on"),
        holder=row.get("holder"),
        claimed_at=row.get("claimed_at"),
        heartbeat_at=row.get("heartbeat_at"),
        lease_expires_at=row.get("lease_expires_at"),
        lease_ttl_seconds=row.get("lease_ttl_seconds"),
        stale=stale,
        stale_for_seconds=stale_for,
        remaining_seconds=remaining,
        summary=row.get("summary"),
        origin=row["updated_origin"],
        agent=row.get("updated_by_agent"),
        client=row.get("updated_by_client"),
        updated_at=row["updated_at"],
        trail=trail,
    )


def inline_tag(row: Row | None, now: datetime) -> str | None:
    """Short board tag for list() lines, or None when the item has no active board state."""
    if not row:
        return None
    stage = row["stage"]
    holder = row.get("holder")
    if stage not in ACTIVE_STAGES and not holder:
        return None
    stale, stale_for, _ = _lease_state(row, now)
    parts: list[str] = []
    if stage == "blocked" and row.get("blocked_on"):
        parts.append(f"blocked on {row['blocked_on']}")
    else:
        parts.append(stage)
    if holder:
        label = render.agent_label(holder) or holder
        if stale and stale_for is not None:
            parts.append(f"@{label} stale, no word for {format_duration(stale_for)}")
        else:
            parts.append(f"@{label}")
    return "board: " + " ".join(parts)


def detail_for_item(tx: ReadTx, project_id: str, project_slug: str, head: Row,
                    type_row: Row, niche_path: str | None, now: datetime, *,
                    qualified: bool = False) -> BoardItem | None:
    """Full BoardItem (with trail) for get(#n), or None if the item has no board state."""
    b = tx.board_row(project_id, head["item_no"])
    if b is None:
        return None
    trail = tx.board_trail(project_id, head["item_no"], limit=TRAIL_MAX)
    joined = {
        **b,
        "memory_id": head["id"],
        "item_content": head["content"],
        "item_status": head["status"],
        "item_type": type_row["slug"],
        "item_kind": type_row["kind"],
        "niche": niche_path,
    }
    return build_board_item(joined, project_slug, now, trail_rows=trail, qualified=qualified)


def _board_order_key(item: BoardItem, caller_agent: str | None) -> tuple:
    """Most actionable first: caller's own claims, stale claims, blocked, in_progress,
    then newest updated, with item_no as unique tie-breaker."""
    mine = 0 if (caller_agent and item.holder == caller_agent) else 1
    if item.stale:
        urgency = 0
    elif item.stage == "blocked":
        urgency = 1
    elif item.stage == "in_progress":
        urgency = 2
    elif item.holder:
        urgency = 3
    elif item.stage == "open":
        urgency = 4
    else:
        urgency = 5
    return (mine, urgency, -item.updated_at.timestamp(), item.project, item.item_no)


# Bounded view cap for board show/overview (prevents unbounded done/dropped growth).
VIEW_DEFAULT_LIMIT = 200
VIEW_MAX_LIMIT = 500
PACK_FETCH_LIMIT = 200


def pack_items(tx: ReadTx, project_id: str, project_slug: str,
               niche_ids: list[str] | None, now: datetime, *,
               caller_agent: str | None = None,
               max_items: int = PACK_MAX_ITEMS,
               max_chars: int = PACK_MAX_CHARS,
               max_bytes: int | None = None,
               stale_only: bool = False) -> tuple[list[BoardItem], int]:
    """Active board items in scope, capped independently of rules and records."""
    rows = tx.board_list(
        project_id,
        niche_ids=niche_ids,
        include_project_wide=True,
        stage="active",
        holder="stale" if stale_only else None,
        stale_at=now if stale_only else None,
        include_done=False,
        limit=PACK_FETCH_LIMIT,
    )
    if not rows:
        return [], 0
    all_items = [build_board_item(r, project_slug, now) for r in rows]
    total_matching = int(rows[0].get("total_rows") or len(all_items))
    all_items.sort(key=lambda b: _board_order_key(b, caller_agent))
    kept: list[BoardItem] = []
    used = 0
    limit = max_bytes if max_bytes is not None else max_chars
    for item in all_items:
        if len(kept) >= max_items:
            break
        line = render.board_line(item)
        size = (len(line.encode("utf-8")) if max_bytes is not None else len(line)) + (1 if kept else 0)
        if kept and used + size > limit:
            break
        kept.append(item)
        used += size
    return kept, max(0, total_matching - len(kept))


def _resolve_blocked_on(tx: ReadTx, project_id: str, self_item_no: int,
                        blocked_on: str | None) -> str | None:
    raw = hygiene.given(blocked_on)
    if raw is None:
        return None
    low = raw.strip().lower()
    if low in ("owner", "user"):
        return "owner"
    target = refs.resolve(tx, raw, project_id=project_id, lock=False)
    if target.head["project_id"] != project_id:
        raise InvalidInput(f"blocked_on {raw!r} is in another project; only items in the same "
                           "project can block each other")
    if target.item_no == self_item_no:
        raise InvalidInput(f"{refs.render(self_item_no)} cannot be blocked on itself")
    return refs.render(target.item_no)


def _finish_notes(tx: ReadTx, project_id: str, project_slug: str, head: Row,
                  kind: str, stage: str) -> list[WriteNote]:
    """Nudge to sync backlog status (if still open) and save any durable outcome as memory."""
    notes: list[WriteNote] = []
    ref = refs.render(head["item_no"])
    if kind == "item" and head["status"] not in ("done", "dropped"):
        notes.append(WriteNote(
            code="board_item_status",
            text=f'Update {ref}\'s backlog status with update(item="{ref}", '
                 f'project="{project_slug}", status="{stage}") if the item itself is {stage}.',
        ))
    live_types = {r["slug"] for r in tx.type_rows(project_id) if r["archived_at"] is None}
    outcome_slugs = [s for s in (*presets.decision_types(), *presets.dead_end_types())
                     if s in live_types]
    if outcome_slugs:
        suggest = " or ".join(f'type="{s}"' for s in outcome_slugs[:2])
        hint = f" ({suggest})"
    else:
        hint = ""
    notes.append(WriteNote(
        code="board_outcome",
        text=f'Outcome nudge: if {ref} settled a decision or hit a dead end, save it as durable '
             f'memory with remember(project="{project_slug}", ...){hint} so future sessions keep it.',
    ))
    return notes


def _check_claim_guard(existing: Row | None, agent: str | None, is_owner: bool,
                       item_label: str, now: datetime, *, for_action: str) -> None:
    """Prevent another agent (named or unnamed) from mutating a live-claimed or stale item."""
    if not existing or not existing.get("holder"):
        return
    holder = existing["holder"]
    if is_owner or (agent is not None and agent == holder):
        return
    stale, stale_for, remaining = _lease_state(existing, now)
    if not stale:
        rem = format_duration(remaining or 1)
        raise Conflict(
            f"{item_label} is claimed by {holder} ({existing['stage']}, lease active, "
            f"{rem} remaining); only {holder} or the owner can {for_action} it."
        )
    elapsed = format_duration(stale_for or 1)
    raise Conflict(
        f"{item_label} has a stale claim by {holder} (stale, no word for {elapsed}); "
        f'claim it first (board action="claim") to take over before changing it.'
    )


def _resolve_target(tx: WriteTx, project: str | None, item: str) -> tuple[Row, refs.Resolved]:
    """Resolve ``item`` inside ``project`` (or from a qualified ref / UUID when project is None)."""
    proj_given = hygiene.given(project)
    if proj_given is not None:
        proj = taxonomy.require_project_row(tx, proj_given)
        resolved = refs.resolve(tx, item, project_id=proj["id"], lock=True)
        if resolved.head["project_id"] != proj["id"]:
            raise InvalidInput(f"{item!r} belongs to another project, not {proj['slug']!r}")
    else:
        resolved = refs.resolve(tx, item, project_id=None, lock=True)
        proj = tx.project_by_id(resolved.head["project_id"])
    if proj.get("archived_at") is not None:
        raise InvalidInput(f"project {proj['slug']!r} is archived")
    return proj, resolved


def _run_write(fn):
    """Map transient store conflicts (deadlock/busy/serialization) to Conflict (409)."""
    store = get_store()
    try:
        return fn(store)
    except Exception as e:
        if store.is_retryable(e):
            raise Conflict("another write conflicted with this board update; try again") from e
        raise


# --------------------------------------------------------------------------- public ops


def show(
    project: str,
    *,
    niche: str | None = None,
    stage: str | None = None,
    agent: str | None = None,
    item: str | None = None,
    include_done: bool = False,
    limit: int = VIEW_DEFAULT_LIMIT,
) -> BoardView:
    """Read the shared board for a project (optionally filtered by niche, stage, agent, or item)."""
    stage_norm = normalize_stage(stage, allow_active=True)
    holder_norm = normalize_claimed_by(agent)
    lim = max(1, min(int(limit), VIEW_MAX_LIMIT))
    caller_agent = (identity.current().agent if identity.current() else None)
    with get_store().snapshot() as tx:
        now = tx.now()
        proj = taxonomy.require_project_row(tx, project)
        pid, slug = proj["id"], proj["slug"]
        niche_path: str | None = None
        niche_ids: list[str] | None = None
        niche_given = hygiene.given(niche)
        if niche_given is not None and niche_given.strip() != taxonomy.PROJECT_WIDE:
            niche_row = taxonomy.require_niche_row(tx, pid, niche_given)
            niche_path = niche_row["slug"]
            niche_ids = tx.niche_subtree_ids(pid, niche_path)

        item_no_filter: int | None = None
        if hygiene.given(item) is not None:
            resolved = refs.resolve(tx, item, project_id=pid, lock=False)
            if resolved.head["project_id"] != pid:
                raise InvalidInput(f"{item!r} belongs to another project, not {slug!r}")
            item_no_filter = resolved.item_no

        rows = tx.board_list(
            pid,
            niche_ids=niche_ids,
            include_project_wide=False,
            stage=stage_norm,
            holder=holder_norm,
            stale_at=now if holder_norm == "stale" else None,
            include_done=include_done or item_no_filter is not None,
            limit=None if item_no_filter is not None else lim,
        )
        if item_no_filter is not None:
            rows = [r for r in rows if r["item_no"] == item_no_filter]
            omitted = 0
        else:
            total_matching = int(rows[0].get("total_rows") or len(rows)) if rows else 0
            omitted = max(0, total_matching - len(rows))
        trails = tx.board_trails_for_items(pid, [r["item_no"] for r in rows], limit=TRAIL_MAX)
        items = [build_board_item(r, slug, now, trail_rows=trails.get(r["item_no"], []))
                 for r in rows]
        items.sort(key=lambda b: _board_order_key(b, caller_agent))
        counts_map = tx.board_counts(project_id=pid, niche_ids=niche_ids, now=now)
    renew_caller_leases()
    return BoardView(
        project=slug,
        niche=niche_path,
        as_of=now,
        total=len(items),
        active=counts_map["active"],
        stale=counts_map["stale"],
        blocked=counts_map["blocked"],
        items=items,
        omitted=omitted,
    )


def overview(
    *,
    project: str | None = None,
    stage: str | None = None,
    agent: str | None = None,
    include_done: bool = False,
    limit: int = VIEW_DEFAULT_LIMIT,
) -> BoardView:
    """Board view for one project or aggregated across all active projects (for Dashboard)."""
    if hygiene.given(project) is not None:
        return show(project, stage=stage, agent=agent, include_done=include_done, limit=limit)
    stage_norm = normalize_stage(stage, allow_active=True)
    holder_norm = normalize_claimed_by(agent)
    lim = max(1, min(int(limit), VIEW_MAX_LIMIT))
    caller_agent = (identity.current().agent if identity.current() else None)
    with get_store().snapshot() as tx:
        now = tx.now()
        projects = [p for p in tx.all_projects() if p["archived_at"] is None]
        all_items: list[BoardItem] = []
        extra = 0
        for p in projects:
            rows = tx.board_list(
                p["id"],
                stage=stage_norm,
                holder=holder_norm,
                stale_at=now if holder_norm == "stale" else None,
                include_done=include_done,
                limit=lim,
            )
            if not rows:
                continue
            total_p = int(rows[0].get("total_rows") or len(rows))
            extra += max(0, total_p - len(rows))
            trails = tx.board_trails_for_items(p["id"], [r["item_no"] for r in rows],
                                               limit=TRAIL_MAX)
            for r in rows:
                all_items.append(build_board_item(
                    r, p["slug"], now, trail_rows=trails.get(r["item_no"], []),
                ))
        all_items.sort(key=lambda b: _board_order_key(b, caller_agent))
        omitted = extra
        if len(all_items) > lim:
            omitted += len(all_items) - lim
            all_items = all_items[:lim]
        counts_map = tx.board_counts(project_id=None, now=now)
    return BoardView(
        project="*",
        niche=None,
        as_of=now,
        total=len(all_items),
        active=counts_map["active"],
        stale=counts_map["stale"],
        blocked=counts_map["blocked"],
        items=all_items,
        omitted=omitted,
    )


def claim(
    project: str | None,
    item: str,
    *,
    ttl_minutes: int | None = None,
    note: str | None = None,
    stage: str | None = None,
    blocked_on: str | None = None,
) -> BoardActionResult:
    """Atomically claim an item with a lease, renew an active claim, or take over a stale one."""
    agent, actor, client, origin, _ = _caller()
    if not agent:
        raise InvalidInput(
            "claiming a task requires a named agent handle (set server-side via "
            f"`{APP} install <client> --agent <handle>`, `{APP} mcp --agent <handle>`, "
            f"`{APP} board claim ... --agent <handle>`, or a hosted per-agent key)."
        )
    ttl_secs = _lease_seconds(ttl_minutes)
    clean_note = _clean_note(note, required=False)
    stage_norm = normalize_stage(stage)
    if stage_norm is not None and stage_norm not in ACTIVE_STAGES:
        raise InvalidInput(f"claim stage must be 'in_progress' or 'blocked', not {stage_norm!r}")
    if hygiene.given(blocked_on) is not None and stage_norm != "blocked":
        raise InvalidInput("blocked_on is only valid when stage='blocked'")

    def _do(store):
        with store.write() as tx:
            now = tx.now()
            proj, resolved = _resolve_target(tx, project, item)
            pid, slug = proj["id"], proj["slug"]
            head = resolved.head
            item_no = resolved.item_no
            item_label = refs.render(item_no)
            blocker = (_resolve_blocked_on(tx, pid, item_no, blocked_on)
                       if stage_norm == "blocked" else None)

            existing = tx.lock_board_row(pid, item_no)
            expires = now + timedelta(seconds=ttl_secs)

            if existing and existing.get("holder"):
                stale, stale_for, remaining = _lease_state(existing, now)
                old_holder = existing["holder"]
                if not stale and old_holder != agent:
                    rem = format_duration(remaining or 1)
                    raise Conflict(
                        f"{item_label} is already claimed by {old_holder} ({existing['stage']}, "
                        f"lease active, {rem} remaining)."
                    )
                if not stale and old_holder == agent:
                    new_stage = stage_norm or existing["stage"]
                    if new_stage not in ACTIVE_STAGES:
                        new_stage = "in_progress"
                    new_blocked = blocker if stage_norm == "blocked" else (
                        existing["blocked_on"] if new_stage == "blocked" else None
                    )
                    new_summary = clean_note if clean_note is not None else existing["summary"]
                    tx.upsert_board(
                        pid, item_no, stage=new_stage, blocked_on=new_blocked,
                        holder=agent, claimed_at=existing["claimed_at"] or now,
                        heartbeat_at=now, lease_expires_at=expires, lease_ttl_seconds=ttl_secs,
                        summary=new_summary, updated_by_agent=agent, updated_by_actor=actor,
                        updated_by_client=client, updated_origin=origin,
                    )
                    if clean_note or stage_norm:
                        trail_text = clean_note or f"renewed lease ({ttl_secs // 60}m, {new_stage})"
                        tx.append_board_trail(
                            pid, item_no, action="note" if (clean_note and not stage_norm) else "stage",
                            stage=new_stage, blocked_on=new_blocked, agent=agent, actor=actor,
                            client=client, origin=origin, summary=trail_text, max_entries=TRAIL_MAX,
                        )
                    return BoardActionResult(
                        action="renew", project=slug, item=item_label, stage=new_stage,
                        blocked_on=new_blocked, holder=agent, lease_minutes=ttl_secs // 60,
                        summary=new_summary,
                    )

                elapsed = format_duration(stale_for or 1)
                new_stage = stage_norm or (
                    existing["stage"] if existing["stage"] == "blocked" else "in_progress"
                )
                new_blocked = blocker if stage_norm == "blocked" else (
                    existing["blocked_on"] if new_stage == "blocked" else None
                )
                new_summary = clean_note if clean_note is not None else existing["summary"]
                if old_holder != agent:
                    tx.upsert_board(
                        pid, item_no, stage=new_stage, blocked_on=new_blocked,
                        holder=agent, claimed_at=now, heartbeat_at=now,
                        lease_expires_at=expires, lease_ttl_seconds=ttl_secs,
                        summary=new_summary, updated_by_agent=agent, updated_by_actor=actor,
                        updated_by_client=client, updated_origin=origin,
                    )
                    trail_base = f"took over from {old_holder} (stale, no word for {elapsed})"
                    trail_text = f"{trail_base}: {clean_note}" if clean_note else trail_base
                    tx.append_board_trail(
                        pid, item_no, action="takeover", stage=new_stage, blocked_on=new_blocked,
                        agent=agent, actor=actor, client=client, origin=origin,
                        summary=trail_text[:NOTE_MAX_CHARS], max_entries=TRAIL_MAX,
                    )
                    tx.audit(head["id"], "board_takeover", actor, {
                        "project_id": pid, "item_no": item_no,
                        "from_agent": old_holder, "to_agent": agent,
                        "stale_for_seconds": stale_for,
                    })
                    return BoardActionResult(
                        action="takeover", project=slug, item=item_label, stage=new_stage,
                        blocked_on=new_blocked, holder=agent, took_over_from=old_holder,
                        stale_for_seconds=stale_for, lease_minutes=ttl_secs // 60,
                        summary=new_summary,
                    )

                tx.upsert_board(
                    pid, item_no, stage=new_stage, blocked_on=new_blocked,
                    holder=agent, claimed_at=existing["claimed_at"] or now,
                    heartbeat_at=now, lease_expires_at=expires, lease_ttl_seconds=ttl_secs,
                    summary=new_summary, updated_by_agent=agent, updated_by_actor=actor,
                    updated_by_client=client, updated_origin=origin,
                )
                trail_base = f"renewed stale lease (no word for {elapsed})"
                trail_text = f"{trail_base}: {clean_note}" if clean_note else trail_base
                tx.append_board_trail(
                    pid, item_no, action="claim", stage=new_stage, blocked_on=new_blocked,
                    agent=agent, actor=actor, client=client, origin=origin,
                    summary=trail_text[:NOTE_MAX_CHARS], max_entries=TRAIL_MAX,
                )
                return BoardActionResult(
                    action="claim", project=slug, item=item_label, stage=new_stage,
                    blocked_on=new_blocked, holder=agent, stale_for_seconds=stale_for,
                    lease_minutes=ttl_secs // 60, summary=new_summary,
                )

            new_stage = stage_norm or (
                existing["stage"] if existing and existing["stage"] == "blocked" else "in_progress"
            )
            new_blocked = blocker if stage_norm == "blocked" else (
                existing["blocked_on"] if existing and new_stage == "blocked" else None
            )
            new_summary = clean_note if clean_note is not None else (
                existing["summary"] if existing else None
            )
            tx.upsert_board(
                pid, item_no, stage=new_stage, blocked_on=new_blocked,
                holder=agent, claimed_at=now, heartbeat_at=now,
                lease_expires_at=expires, lease_ttl_seconds=ttl_secs,
                summary=new_summary, updated_by_agent=agent, updated_by_actor=actor,
                updated_by_client=client, updated_origin=origin,
            )
            trail_text = clean_note or f"claimed by {agent} ({ttl_secs // 60}m lease)"
            tx.append_board_trail(
                pid, item_no, action="claim", stage=new_stage, blocked_on=new_blocked,
                agent=agent, actor=actor, client=client, origin=origin,
                summary=trail_text, max_entries=TRAIL_MAX,
            )
            return BoardActionResult(
                action="claim", project=slug, item=item_label, stage=new_stage,
                blocked_on=new_blocked, holder=agent, lease_minutes=ttl_secs // 60,
                summary=new_summary,
            )

    res = _run_write(_do)
    renew_caller_leases()
    return res


def set_stage(
    project: str | None,
    item: str,
    stage: str,
    *,
    blocked_on: str | None = None,
    note: str | None = None,
) -> BoardActionResult:
    """Move an item's coordination stage (open, in_progress, blocked, done, dropped)."""
    agent, actor, client, origin, is_owner = _caller()
    stage_norm = normalize_stage(stage)
    if stage_norm is None:
        raise InvalidInput(f"stage is required; one of: {', '.join(STAGES)}")
    if hygiene.given(blocked_on) is not None and stage_norm != "blocked":
        raise InvalidInput("blocked_on is only valid when stage='blocked'")
    clean_note = _clean_note(note, required=False)

    def _do(store):
        with store.write() as tx:
            now = tx.now()
            proj, resolved = _resolve_target(tx, project, item)
            pid, slug = proj["id"], proj["slug"]
            head = resolved.head
            item_no = resolved.item_no
            item_label = refs.render(item_no)
            trow = tx.type_by_id(head["type_id"])
            blocker = (_resolve_blocked_on(tx, pid, item_no, blocked_on)
                       if stage_norm == "blocked" else None)

            existing = tx.lock_board_row(pid, item_no)
            _check_claim_guard(existing, agent, is_owner, item_label, now, for_action="change")

            old_holder = existing.get("holder") if existing else None
            # Lease transition rules:
            # - open / done / dropped release any active lease (owner force-clear audited).
            # - in_progress / blocked renew the holder's lease ONLY if still active (never
            #   silently revive an already-lapsed lease without an explicit claim).
            if stage_norm in FINISHED_STAGES or stage_norm == "open":
                holder = claimed_at = heartbeat_at = lease_expires_at = ttl_secs = None
            elif existing and old_holder:
                holder = old_holder
                claimed_at = existing["claimed_at"]
                ttl_secs = existing["lease_ttl_seconds"] or (DEFAULT_LEASE_MINUTES * 60)
                active_lease = bool(existing.get("lease_expires_at")
                                    and existing["lease_expires_at"] > now)
                if agent == holder and active_lease:
                    heartbeat_at = now
                    lease_expires_at = now + timedelta(seconds=ttl_secs)
                else:
                    heartbeat_at = existing["heartbeat_at"]
                    lease_expires_at = existing["lease_expires_at"]
            else:
                holder = claimed_at = heartbeat_at = lease_expires_at = ttl_secs = None

            new_summary = clean_note if clean_note is not None else (
                existing["summary"] if existing else None
            )
            tx.upsert_board(
                pid, item_no, stage=stage_norm, blocked_on=blocker,
                holder=holder, claimed_at=claimed_at, heartbeat_at=heartbeat_at,
                lease_expires_at=lease_expires_at, lease_ttl_seconds=ttl_secs,
                summary=new_summary, updated_by_agent=agent, updated_by_actor=actor,
                updated_by_client=client, updated_origin=origin,
            )
            stage_label = f"blocked on {blocker}" if (stage_norm == "blocked" and blocker) else stage_norm
            trail_text = f"{stage_label}: {clean_note}" if clean_note else f"stage set to {stage_label}"
            tx.append_board_trail(
                pid, item_no, action="stage", stage=stage_norm, blocked_on=blocker,
                agent=agent, actor=actor, client=client, origin=origin,
                summary=trail_text[:NOTE_MAX_CHARS], max_entries=TRAIL_MAX,
            )
            if is_owner and old_holder and holder is None:
                tx.audit(head["id"], "board_release", actor, {
                    "project_id": pid, "item_no": item_no,
                    "released_agent": old_holder, "via_stage": stage_norm,
                })
            notes = (_finish_notes(tx, pid, slug, head, trow["kind"], stage_norm)
                     if stage_norm in FINISHED_STAGES else [])
            return BoardActionResult(
                action="stage", project=slug, item=item_label, stage=stage_norm,
                blocked_on=blocker, holder=holder,
                lease_minutes=(ttl_secs // 60) if (holder and ttl_secs) else None,
                summary=new_summary, notes=notes,
            )

    res = _run_write(_do)
    renew_caller_leases()
    return res


def release(project: str | None, item: str, *, note: str | None = None) -> BoardActionResult:
    """Release an active or stale lease (holder or owner only; another agent must take over)."""
    agent, actor, client, origin, is_owner = _caller()
    clean_note = _clean_note(note, required=False)

    def _do(store):
        with store.write() as tx:
            now = tx.now()
            proj, resolved = _resolve_target(tx, project, item)
            pid, slug = proj["id"], proj["slug"]
            head = resolved.head
            item_no = resolved.item_no
            item_label = refs.render(item_no)
            existing = tx.lock_board_row(pid, item_no)
            if not existing or not existing.get("holder"):
                raise InvalidInput(f"{item_label} is not currently claimed.")
            old_holder = existing["holder"]
            if not is_owner and (agent is None or agent != old_holder):
                stale, stale_for, remaining = _lease_state(existing, now)
                if stale:
                    elapsed = format_duration(stale_for or 1)
                    raise Conflict(
                        f"{item_label} has a stale claim by {old_holder} (stale, no word for "
                        f'{elapsed}); use action="claim" to take it over.'
                    )
                rem = format_duration(remaining or 1)
                raise Conflict(
                    f"{item_label} is claimed by {old_holder} (lease active, {rem} remaining); "
                    f"only {old_holder} or the owner can release it."
                )

            new_stage = "open" if existing["stage"] == "in_progress" else existing["stage"]
            new_blocked = existing["blocked_on"] if new_stage == "blocked" else None
            new_summary = clean_note if clean_note is not None else existing["summary"]
            tx.upsert_board(
                pid, item_no, stage=new_stage, blocked_on=new_blocked,
                holder=None, claimed_at=None, heartbeat_at=None,
                lease_expires_at=None, lease_ttl_seconds=None,
                summary=new_summary, updated_by_agent=agent, updated_by_actor=actor,
                updated_by_client=client, updated_origin=origin,
            )
            owner_force = is_owner and bool(old_holder)
            base = f"released {old_holder}'s claim (by owner)" if owner_force else f"released by {old_holder}"
            trail_text = f"{base}: {clean_note}" if clean_note else base
            tx.append_board_trail(
                pid, item_no, action="release", stage=new_stage, blocked_on=new_blocked,
                agent=agent, actor=actor, client=client, origin=origin,
                summary=trail_text[:NOTE_MAX_CHARS], max_entries=TRAIL_MAX,
            )
            if owner_force:
                tx.audit(head["id"], "board_release", actor, {
                    "project_id": pid, "item_no": item_no, "released_agent": old_holder,
                })
            return BoardActionResult(
                action="release", project=slug, item=item_label, stage=new_stage,
                blocked_on=new_blocked, holder=None, summary=new_summary,
            )

    res = _run_write(_do)
    renew_caller_leases()
    return res


def add_note(project: str | None, item: str, note: str) -> BoardActionResult:
    """Append a short progress line to an item's capped trail (renews holder's active lease)."""
    agent, actor, client, origin, is_owner = _caller()
    clean_note = _clean_note(note, required=True)
    assert clean_note is not None

    def _do(store):
        with store.write() as tx:
            now = tx.now()
            proj, resolved = _resolve_target(tx, project, item)
            pid, slug = proj["id"], proj["slug"]
            item_no = resolved.item_no
            item_label = refs.render(item_no)
            existing = tx.lock_board_row(pid, item_no)
            _check_claim_guard(existing, agent, is_owner, item_label, now, for_action="note on")

            stage = existing["stage"] if existing else "open"
            blocked_on = existing["blocked_on"] if existing else None
            holder = existing["holder"] if existing else None
            claimed_at = existing["claimed_at"] if existing else None
            ttl_secs = existing["lease_ttl_seconds"] if existing else None
            heartbeat_at = existing["heartbeat_at"] if existing else None
            lease_expires_at = existing["lease_expires_at"] if existing else None
            # Renew only while lease is still active; never silently revive a stale lease.
            if holder and agent == holder and lease_expires_at and lease_expires_at > now:
                ttl_secs = ttl_secs or (DEFAULT_LEASE_MINUTES * 60)
                heartbeat_at = now
                lease_expires_at = now + timedelta(seconds=ttl_secs)

            tx.upsert_board(
                pid, item_no, stage=stage, blocked_on=blocked_on,
                holder=holder, claimed_at=claimed_at, heartbeat_at=heartbeat_at,
                lease_expires_at=lease_expires_at, lease_ttl_seconds=ttl_secs,
                summary=clean_note, updated_by_agent=agent, updated_by_actor=actor,
                updated_by_client=client, updated_origin=origin,
            )
            tx.append_board_trail(
                pid, item_no, action="note", stage=stage, blocked_on=blocked_on,
                agent=agent, actor=actor, client=client, origin=origin,
                summary=clean_note, max_entries=TRAIL_MAX,
            )
            return BoardActionResult(
                action="note", project=slug, item=item_label, stage=stage,
                blocked_on=blocked_on, holder=holder,
                lease_minutes=(ttl_secs // 60) if (holder and ttl_secs) else None,
                summary=clean_note,
            )

    res = _run_write(_do)
    renew_caller_leases()
    return res


def counts(*, project: str | None = None) -> dict[str, int]:
    """Counts across live active items: active, stale, blocked."""
    with get_store().read() as tx:
        pid = taxonomy.require_project_row(tx, project)["id"] if project else None
        return tx.board_counts(project_id=pid, now=tx.now())


def sync_item_finished(tx: WriteTx, project_id: str, item_no: int, memory_id: str,
                       new_status: str, *, actor: str | None = None) -> None:
    """When update() sets an item's memory status to done/dropped, enforce the claim guard
    and close any open board entry."""
    if new_status not in FINISHED_STAGES:
        return
    existing = tx.lock_board_row(project_id, item_no)
    if not existing:
        return
    agent, caller_actor, client, origin, is_owner = _caller()
    effective_actor = actor or caller_actor
    _check_claim_guard(existing, agent, is_owner, refs.render(item_no), tx.now(),
                       for_action="close")
    old_holder = existing.get("holder")
    if existing["stage"] == new_status and not old_holder:
        return
    tx.upsert_board(
        project_id, item_no, stage=new_status, blocked_on=None,
        holder=None, claimed_at=None, heartbeat_at=None,
        lease_expires_at=None, lease_ttl_seconds=None,
        summary=existing["summary"], updated_by_agent=agent, updated_by_actor=effective_actor,
        updated_by_client=client, updated_origin=origin,
    )
    tx.append_board_trail(
        project_id, item_no, action="stage", stage=new_status, blocked_on=None,
        agent=agent, actor=effective_actor, client=client, origin=origin,
        summary=f"item status set to {new_status}", max_entries=TRAIL_MAX,
    )
    if is_owner and old_holder:
        tx.audit(memory_id, "board_release", effective_actor, {
            "project_id": project_id, "item_no": item_no,
            "released_agent": old_holder, "via_item_status": new_status,
        })


def guard_item_removal(tx: WriteTx, project_id: str, item_no: int, memory_id: str,
                       *, for_action: str, actor: str | None = None) -> None:
    """Enforce the board claim guard before merging or forgetting a live item, and audit
    an owner-driven release when removing a claimed item."""
    existing = tx.lock_board_row(project_id, item_no)
    if not existing:
        return
    agent, caller_actor, _client, _origin, is_owner = _caller()
    effective_actor = actor or caller_actor
    _check_claim_guard(existing, agent, is_owner, refs.render(item_no), tx.now(),
                       for_action=for_action)
    old_holder = existing.get("holder")
    if is_owner and old_holder:
        tx.audit(memory_id, "board_release", effective_actor, {
            "project_id": project_id, "item_no": item_no,
            "released_agent": old_holder, "via_action": for_action,
        })


def renew_caller_leases() -> None:
    """Renew active (non-lapsed) leases held by the current named agent (throttled, best-effort)."""
    caller = identity.current()
    if not caller or not caller.agent:
        return
    try:
        get_store().renew_leases(caller.agent, min_interval_seconds=RENEW_INTERVAL_SECONDS)
    except Exception:  # noqa: BLE001 - best-effort bookkeeping never fails a call
        global _renew_failed_logged
        if not _renew_failed_logged:
            _renew_failed_logged = True
            logger.warning("could not renew active board leases; call is unaffected",
                           exc_info=True)
