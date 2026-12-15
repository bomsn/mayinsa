"""Agent-to-agent handoff notes over the storage seam (Postgres & SQLite identical).

Handoff notes are short, bounded, operational notes stored in ``fg_notes`` (never as
``fg_memories`` versions). They cross an untrusted agent-to-agent boundary (OWASP ASI06 /
ASI07), so:
- Sender identity (``from_agent``, ``from_actor``, ``from_client``, ``origin``) is stamped
  exclusively from server-side ``identity.current()`` (never tool arguments).
- Payloads are capped at 400 chars, stripped of NUL bytes, secret-checked, and rendered with
  explicit untrusted-data framing and forged-tag neutralization.
- SQL-enforced per-sender rate limits (30/hr per project) and active caps (200/project) plus
  bounded TTL (default 72h, max 168h) prevent unbounded inbox growth.
- Notes attached to an item follow merges (``repoint_item_notes``), auto-ack on soft forget
  (``ack_item_notes``), and are hard-deleted on item purge (``delete_item_notes``).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from .. import identity
from ..models import HandoffActionResult, HandoffList, HandoffNote
from ..store import get_store
from ..store.base import ReadTx, Row
from . import board, hygiene, refs, render, taxonomy
from .errors import Conflict, InvalidInput, NotFound

BODY_MAX_CHARS = 400
DEFAULT_TTL_HOURS = 72
MIN_TTL_HOURS = 1
MAX_TTL_HOURS = 168
RATE_LIMIT_PER_HOUR = 30
MAX_ACTIVE_PER_PROJECT = 200
PACK_MAX_NOTES = 8
PACK_MAX_CHARS = 1200
LIST_DEFAULT_LIMIT = 50
LIST_MAX_LIMIT = 200
ITEM_DETAIL_LIMIT = 20


def _caller() -> tuple[str | None, str | None, str | None, str, bool]:
    """(agent, actor, client, origin, is_owner) from server-side caller context."""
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


def _clean_body(value: str | None) -> str:
    raw = hygiene.given(value)
    if raw is None:
        raise InvalidInput("body is required and cannot be blank")
    if "\x00" in raw:
        raise InvalidInput("handoff note body may not contain NUL bytes")
    if hygiene.has_control_chars(raw):
        raise InvalidInput("handoff note body may not contain control characters")
    text = " ".join(hygiene.strip_invisible(raw).split())
    if not text:
        raise InvalidInput("body is required and cannot be blank")
    if len(text) > BODY_MAX_CHARS:
        raise InvalidInput(
            f"handoff note is {len(text)} chars (max {BODY_MAX_CHARS}); "
            "keep handoff notes brief and save long findings with remember()"
        )
    if hygiene.has_secret(text):
        raise InvalidInput(
            "handoff note refused: looks like a secret or credential "
            "(never put secrets in handoff notes)"
        )
    return text


def _ttl_hours(value: int | None) -> int:
    if value is None:
        return DEFAULT_TTL_HOURS
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidInput(f"ttl_hours must be a whole number ({MIN_TTL_HOURS}..{MAX_TTL_HOURS})")
    if not MIN_TTL_HOURS <= value <= MAX_TTL_HOURS:
        raise InvalidInput(
            f"ttl_hours must be {MIN_TTL_HOURS}..{MAX_TTL_HOURS}, got {value}"
        )
    return value


def _clean_agent_filter(value: str | None, *, caller_agent: str | None = None,
                        allow_me: bool = False) -> str | None:
    raw = hygiene.given(value)
    if raw is None:
        return None
    if allow_me and raw.strip().lower() == "me":
        if not caller_agent:
            raise InvalidInput("to_agent='me' requires a named agent handle")
        return caller_agent
    return taxonomy.slugify_agent(raw)


def _clean_limit(value: int | None) -> int:
    if value is None:
        return LIST_DEFAULT_LIMIT
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise InvalidInput(f"limit must be a positive integer (1..{LIST_MAX_LIMIT})")
    return min(value, LIST_MAX_LIMIT)


def _parse_note_id(note_id: str | None) -> str:
    raw = hygiene.given(note_id)
    if raw is None:
        raise InvalidInput("id is required to acknowledge a handoff note")
    try:
        return str(uuid.UUID(raw.strip()))
    except ValueError as e:
        raise NotFound(f"no handoff note {raw.strip()[:40]!r}") from e


def build_note(row: Row, now: datetime, *, qualified: bool = False) -> HandoffNote:
    project = row["project"]
    item_no = row.get("item_no")
    item_label = refs.render(item_no, project if qualified else None) if item_no is not None else None
    expires_at: datetime = row["expires_at"]
    acked_at: datetime | None = row.get("acked_at")
    expired = expires_at <= now
    remaining: int | None = None
    if acked_at is None and not expired:
        remaining = max(1, int((expires_at - now).total_seconds()))
    return HandoffNote(
        id=row["id"],
        project=project,
        item=item_label,
        item_no=item_no,
        niche=row.get("niche"),
        from_agent=row.get("from_agent"),
        to_agent=row.get("to_agent"),
        origin=row["origin"],
        client=row.get("from_client"),
        body=row["body"],
        created_at=row["created_at"],
        expires_at=expires_at,
        acked_at=acked_at,
        acked_by_agent=row.get("acked_by_agent"),
        expired=expired,
        remaining_seconds=remaining,
    )


def _pack_order_key(note: HandoffNote, caller_agent: str | None) -> tuple:
    """Direct notes to this agent first, then broadcast notes, newest first."""
    direct = 0 if (caller_agent and note.to_agent == caller_agent) else 1
    return (direct, -note.created_at.timestamp(), note.project, note.id)


def pack_notes(
    tx: ReadTx, project_id: str, project_slug: str,
    niche_ids: list[str] | None, now: datetime, *,
    caller_agent: str | None = None,
    max_notes: int = PACK_MAX_NOTES,
    max_chars: int = PACK_MAX_CHARS,
    max_bytes: int | None = None,
    exclude_self_broadcasts: bool = False,
) -> tuple[list[HandoffNote], int]:
    """Unread, non-expired handoff notes in scope, capped independently of rules and budget."""
    rows = tx.notes_list(
        project_id,
        niche_ids=niche_ids,
        include_project_wide=True,
        for_recipient=caller_agent,
        only_unaddressed=caller_agent is None,
        now=now,
        include_acked=False,
        include_expired=False,
        limit=MAX_ACTIVE_PER_PROJECT,
    )
    if not rows:
        return [], 0
    all_notes = [build_note(r, now) for r in rows]
    if exclude_self_broadcasts and caller_agent is not None:
        all_notes = [
            n for n in all_notes
            if not (n.from_agent == caller_agent and n.to_agent is None)
        ]
        if not all_notes:
            return [], 0
    all_notes.sort(key=lambda n: _pack_order_key(n, caller_agent))
    kept: list[HandoffNote] = []
    used = 0
    limit = max_bytes if max_bytes is not None else max_chars
    for note in all_notes:
        if len(kept) >= max_notes:
            break
        line = render.handoff_line(note)
        size = (len(line.encode("utf-8")) if max_bytes is not None else len(line)) + (1 if kept else 0)
        if kept and used + size > limit:
            break
        kept.append(note)
        used += size
    return kept, len(all_notes) - len(kept)


def notes_for_item(
    tx: ReadTx, project_id: str, item_no: int, now: datetime, *,
    qualified: bool = False,
) -> list[HandoffNote]:
    """Unread, non-expired handoff notes attached to one item (for get(#n))."""
    rows = tx.notes_list(
        project_id,
        item_no=item_no,
        now=now,
        include_acked=False,
        include_expired=False,
        limit=ITEM_DETAIL_LIMIT,
    )
    return [build_note(r, now, qualified=qualified) for r in rows]


def _run_write(fn):
    store = get_store()
    try:
        return fn(store)
    except Exception as e:
        if store.is_retryable(e):
            raise Conflict("another write conflicted with this handoff note; try again") from e
        raise


# --------------------------------------------------------------------------- public ops


def send(
    project: str | None,
    body: str,
    *,
    item: str | None = None,
    niche: str | None = None,
    to_agent: str | None = None,
    ttl_hours: int | None = None,
) -> HandoffActionResult:
    """Create a short, bounded, server-attributed handoff note."""
    agent, actor, client, origin, _ = _caller()
    clean_body = _clean_body(body)
    hours = _ttl_hours(ttl_hours)
    target_agent = _clean_agent_filter(to_agent)
    proj_given = hygiene.given(project)
    item_given = hygiene.given(item)
    niche_given = hygiene.given(niche)
    if proj_given is None and item_given is None:
        raise InvalidInput("project is required to send a handoff note")

    def _do(store):
        with store.write() as tx:
            now = tx.now()
            item_no: int | None = None
            item_niche_id: str | None = None
            if item_given is not None:
                if proj_given is not None:
                    proj = taxonomy.require_project_row(tx, proj_given)
                    resolved = refs.resolve(tx, item_given, project_id=proj["id"], lock=True)
                    if resolved.head["project_id"] != proj["id"]:
                        raise InvalidInput(
                            f"{item_given!r} belongs to another project, not {proj['slug']!r}"
                        )
                else:
                    resolved = refs.resolve(tx, item_given, project_id=None, lock=True)
                    proj = tx.project_by_id(resolved.head["project_id"])
                item_no = resolved.item_no
                item_niche_id = resolved.head.get("niche_id")
            else:
                assert proj_given is not None
                proj = taxonomy.require_project_row(tx, proj_given)

            pid, slug = proj["id"], proj["slug"]
            if proj.get("archived_at") is not None:
                raise InvalidInput(f"project {slug!r} is archived")

            # Resolve explicit niche (validated) before taking the note lock, while deferring
            # caller default_niche creation until after rate-limit/cap checks pass.
            niche_id: str | None = None
            niche_slug: str | None = None
            pending_default_niche: str | None = None
            if niche_given is not None:
                if niche_given.strip() != taxonomy.PROJECT_WIDE:
                    nrow = taxonomy.require_niche_row(tx, pid, niche_given)
                    niche_id, niche_slug = nrow["id"], nrow["slug"]
            elif item_niche_id is not None:
                niche_id = item_niche_id
                niche_slug = tx.niche_path(item_niche_id)
            elif target_agent is None:
                # Only default unaddressed (team/department) broadcasts to caller's department;
                # direct cross-department handoffs (`to_agent`) stay unattached to sender's niche.
                default_niche = taxonomy.caller_default_niche(slug)
                if default_niche is not None:
                    existing_niche = tx.niche(pid, default_niche)
                    if existing_niche:
                        niche_id, niche_slug = existing_niche["id"], existing_niche["slug"]
                    else:
                        pending_default_niche = default_niche

            tx.lock_notes_project(pid)
            since_hour = now - timedelta(hours=1)
            recent = tx.count_recent_notes(
                pid, from_agent=agent, from_actor=actor, since=since_hour,
            )
            if recent >= RATE_LIMIT_PER_HOUR:
                raise Conflict(
                    f"handoff note rate limit reached ({RATE_LIMIT_PER_HOUR}/hour per sender in "
                    f"{slug}); wait before sending more notes"
                )
            active = tx.count_active_notes(pid, now=now)
            if active >= MAX_ACTIVE_PER_PROJECT:
                raise Conflict(
                    f"{slug} already has {MAX_ACTIVE_PER_PROJECT} unread handoff notes "
                    '(the cap); acknowledge old notes with handoff(action="ack", id=...) first'
                )

            if pending_default_niche is not None:
                nrow = taxonomy.ensure_niche_row(tx, pid, pending_default_niche)
                niche_id, niche_slug = nrow["id"], nrow["slug"]

            expires_at = now + timedelta(hours=hours)
            row = tx.insert_note(
                pid,
                item_no=item_no,
                niche_id=niche_id,
                from_agent=agent,
                from_actor=actor,
                from_client=client,
                origin=origin,
                to_agent=target_agent,
                body=clean_body,
                expires_at=expires_at,
            )
            return HandoffActionResult(
                action="send",
                project=slug,
                id=row["id"],
                item=refs.render(item_no) if item_no is not None else None,
                niche=niche_slug,
                from_agent=agent,
                to_agent=target_agent,
                body=clean_body,
                expires_at=row["expires_at"],
            )

    res = _run_write(_do)
    board.renew_caller_leases()
    return res


def list_notes(
    project: str,
    *,
    niche: str | None = None,
    item: str | None = None,
    to_agent: str | None = None,
    from_agent: str | None = None,
    include_acked: bool = False,
    include_expired: bool = False,
    limit: int = LIST_DEFAULT_LIMIT,
) -> HandoffList:
    """List handoff notes in one project (unread non-expired by default)."""
    caller_agent = identity.current().agent if identity.current() else None
    to_norm = _clean_agent_filter(to_agent, caller_agent=caller_agent, allow_me=True)
    from_norm = _clean_agent_filter(from_agent)
    lim = _clean_limit(limit)
    with get_store().snapshot() as tx:
        now = tx.now()
        proj = taxonomy.require_project_row(tx, project)
        pid, slug = proj["id"], proj["slug"]
        niche_path: str | None = None
        niche_ids: list[str] | None = None
        niche_given = hygiene.given(niche)
        if niche_given is not None and niche_given.strip() != taxonomy.PROJECT_WIDE:
            nrow = taxonomy.require_niche_row(tx, pid, niche_given)
            niche_path = nrow["slug"]
            niche_ids = tx.niche_subtree_ids(pid, niche_path)

        item_no: int | None = None
        if hygiene.given(item) is not None:
            resolved = refs.resolve(tx, item, project_id=pid, lock=False)
            if resolved.head["project_id"] != pid:
                raise InvalidInput(f"{item!r} belongs to another project, not {slug!r}")
            item_no = resolved.item_no

        rows = tx.notes_list(
            pid,
            niche_ids=niche_ids,
            include_project_wide=False,
            item_no=item_no,
            to_agent=to_norm,
            from_agent=from_norm,
            now=now,
            include_acked=include_acked,
            include_expired=include_expired,
            limit=lim + 1,
        )
        has_more = len(rows) > lim
        rows = rows[:lim]
        notes = [build_note(r, now) for r in rows]
        unread = tx.notes_counts(project_id=pid, niche_ids=niche_ids, now=now)["unread"]
    board.renew_caller_leases()
    return HandoffList(
        project=slug,
        niche=niche_path,
        as_of=now,
        total=len(notes),
        unread=unread,
        has_more=has_more,
        notes=notes,
    )


def overview(
    *,
    project: str | None = None,
    include_acked: bool = False,
    limit: int = LIST_DEFAULT_LIMIT,
) -> HandoffList:
    """Unread handoff notes for one project or across all active projects (for Dashboard)."""
    if hygiene.given(project) is not None:
        return list_notes(project, include_acked=include_acked, limit=limit)
    lim = _clean_limit(limit)
    with get_store().snapshot() as tx:
        now = tx.now()
        projects = [p for p in tx.all_projects() if p["archived_at"] is None]
        all_notes: list[HandoffNote] = []
        any_more = False
        for p in projects:
            rows = tx.notes_list(
                p["id"],
                now=now,
                include_acked=include_acked,
                include_expired=False,
                limit=lim + 1,
            )
            if len(rows) > lim:
                any_more = True
                rows = rows[:lim]
            for r in rows:
                all_notes.append(build_note(r, now, qualified=False))
        all_notes.sort(key=lambda n: (-n.created_at.timestamp(), n.project, n.id))
        has_more = any_more or len(all_notes) > lim
        all_notes = all_notes[:lim]
        unread = tx.notes_counts(project_id=None, now=now)["unread"]
    return HandoffList(
        project="*",
        niche=None,
        as_of=now,
        total=len(all_notes),
        unread=unread,
        has_more=has_more,
        notes=all_notes,
    )


def ack(note_id: str, *, project: str | None = None) -> HandoffActionResult:
    """Acknowledge a handoff note (idempotent; targeted notes restrict ack to recipient/sender/owner)."""
    agent, actor, _, origin, is_owner = _caller()
    uid = _parse_note_id(note_id)
    proj_given = hygiene.given(project)

    def _do(store):
        with store.write() as tx:
            row = tx.note_by_id(uid)
            if row is None:
                raise NotFound(f"no handoff note {uid}")
            if proj_given is not None:
                proj = taxonomy.require_project_row(tx, proj_given)
                if row["project_id"] != proj["id"]:
                    raise NotFound(f"no handoff note {uid} in project {proj['slug']!r}")
            to_agent = row.get("to_agent")
            from_agent = row.get("from_agent")
            if to_agent is not None and not is_owner:
                allowed = {to_agent}
                if from_agent is not None:
                    allowed.add(from_agent)
                if agent is None or agent not in allowed:
                    raise Conflict(
                        f"handoff note {uid[:8]} is addressed to {to_agent}; only {to_agent}"
                        + (f", {from_agent}" if from_agent else "")
                        + ", or the owner can acknowledge it."
                    )
            if row.get("acked_at") is not None:
                return HandoffActionResult(
                    action="ack",
                    project=row["project"],
                    id=row["id"],
                    item=refs.render(row["item_no"]) if row.get("item_no") is not None else None,
                    niche=row.get("niche"),
                    from_agent=from_agent,
                    to_agent=to_agent,
                    acked_at=row["acked_at"],
                    already_acked=True,
                )
            updated = tx.ack_note(
                uid, acked_by_agent=agent, acked_by_actor=actor, acked_origin=origin,
            )
            if updated is not None:
                acked_at = updated["acked_at"]
            else:
                latest = tx.note_by_id(uid)
                acked_at = latest["acked_at"] if (latest and latest.get("acked_at")) else tx.now()
            return HandoffActionResult(
                action="ack",
                project=row["project"],
                id=row["id"],
                item=refs.render(row["item_no"]) if row.get("item_no") is not None else None,
                niche=row.get("niche"),
                from_agent=from_agent,
                to_agent=to_agent,
                acked_at=acked_at,
                already_acked=updated is None,
            )

    res = _run_write(_do)
    board.renew_caller_leases()
    return res


def counts(*, project: str | None = None) -> dict[str, int]:
    """Unread, non-expired handoff note count."""
    with get_store().read() as tx:
        pid = taxonomy.require_project_row(tx, project)["id"] if project else None
        return tx.notes_counts(project_id=pid, now=tx.now())
