"""Human browsing complements agent recall: complete, paginated, and history-aware.

Server-only (the dashboard): its queries are Postgres SQL on the store transaction's
cursor, outside the storage seam. Shared rules (project lookup, taxonomy) go through the
same helpers the agent path uses.
"""

import base64
import binascii
import json
import re
from datetime import datetime
from uuid import UUID

from ..db import cursor
from ..models import RememberResult
from ..store import get_store
from . import kinds, refs, render, taxonomy
from .errors import Conflict, InvalidInput, NotFound

# ROI = impact x confidence / effort, only when all three are scored (kinds.roi).
_ROI = ("CASE WHEN jsonb_typeof(m.fields->'impact') = 'number' "
        "AND jsonb_typeof(m.fields->'confidence') = 'number' "
        "AND jsonb_typeof(m.fields->'effort') = 'number' AND (m.fields->>'effort')::numeric > 0 "
        "THEN round((m.fields->>'impact')::numeric * (m.fields->>'confidence')::numeric "
        "/ (m.fields->>'effort')::numeric, 2) END")


def _select(*, body: bool, extra: str = "") -> str:
    """A row as the dashboard shows it. A list carries what a card shows; the reader
    also gets the long body, which can run to 16,000 characters. ``extra`` adds columns
    one read needs (each ending in a comma)."""
    return f"""
SELECT m.id::text, m.item_no, m.status, m.origin, m.client, m.agent, m.content, m.metadata, m.subject,
       m.tier, m.source,{extra}
       (SELECT min(l.to_item) FROM fg_links l WHERE l.project_id = m.project_id
         AND l.from_item = m.item_no AND l.kind = 'merged_into') AS merged_into_item,
       m.created_at, m.updated_at, m.expired_at, m.valid_from, m.valid_to,
       m.supersedes_id::text, m.superseded_by_id::text, m.fields, {_ROI} AS roi,
       coalesce(length(m.body), 0) AS body_chars,{" m.body," if body else ""}
       p.slug AS project, coalesce(p.title,p.slug) AS project_title,
       t.slug AS type, coalesce(t.title,t.slug) AS type_title, t.surfacing_policy, t.kind,
       t.merge_mode, t.char_limit,
       n.slug AS niche, n.title AS niche_title
FROM fg_memories m JOIN fg_projects p ON p.id=m.project_id
JOIN fg_types t ON t.id=m.type_id LEFT JOIN fg_niches n ON n.id=m.niche_id
"""


_SELECT = _select(body=False)
_HISTORY_SELECT = _select(body=False, extra=" CASE WHEN m.id IN (SELECT id FROM merged) "
                                           "THEN m.item_no END AS merged_from,")
_ITEM_QUERY = re.compile(r"#(\d{1,12})", re.ASCII)
_SORTS = {"updated": "updated_at DESC, id DESC",
          "newest": "created_at DESC, id DESC",
          "roi": "roi DESC NULLS LAST, updated_at DESC, id DESC"}
# 'unfinished' is what a backlog view means by default: still to do (kinds.OPEN_ITEM_STATUSES).
_ALL_STATUSES = sorted({s for v in kinds.STATUSES.values() for s in v})


def _shown(row: dict) -> dict:
    """A row as the dashboard shows it: the client and agent named as every read names them."""
    row["client"] = render.client_label(row.get("client"))
    row["agent"] = render.agent_label(row.get("agent"))
    return row


def _id(value: str) -> str:
    try:
        return str(UUID(value))
    except ValueError as e:
        raise InvalidInput("invalid memory ID") from e


def browse(*, project: str | None = None, type: str | None = None,
           niche: str | None = None, query: str = "", state: str = "active",
           offset: int = 0, limit: int = 40, kind: str | None = None,
           status: str | None = None, sort: str = "updated") -> dict:
    """A page of the library, newest change first (or by ROI), with counts per kind.

    ``kind`` narrows to rules, the backlog (items), records, notes or pointers; ``status``
    to one lifecycle status, or 'unfinished' (still to do). A query of the form '#12'
    finds that item."""
    if state not in ("active", "archived", "all"):
        raise InvalidInput("invalid memory state")
    if not 1 <= limit <= 100 or offset < 0 or len(query) > 300:
        raise InvalidInput("invalid pagination or search")
    if kind and kind not in kinds.KINDS:
        raise InvalidInput("invalid kind")
    if status and status != "unfinished" and status not in _ALL_STATUSES:
        raise InvalidInput("invalid status")
    if sort not in _SORTS:
        raise InvalidInput("invalid sort")
    conditions, params = ["p.archived_at IS NULL"], []
    with get_store().read() as read:
        cur = read.cur
        if project:
            proj = taxonomy.require_project_row(read, project)
            conditions.append("m.project_id=%s")
            params.append(proj["id"])
        for column, value in (("t.slug", type), ("n.slug", niche)):
            if value:
                conditions.append(f"{column}=%s")
                params.append(value)
        if state == "active":
            conditions.append("m.expired_at IS NULL AND m.tier <> 'archive'")
        elif state == "archived":
            conditions.append("(m.expired_at IS NOT NULL OR m.tier='archive')")
        item_ref = _ITEM_QUERY.fullmatch(query.strip()) if query else None
        if item_ref:
            conditions.append("m.item_no=%s")
            params.append(int(item_ref.group(1)))
        elif query:
            pattern = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            conditions.append("(m.content ILIKE %s OR coalesce(m.body, '') ILIKE %s "
                              "OR m.metadata::text ILIKE %s OR m.subject ILIKE %s)")
            params.extend([pattern] * 4)
        statuses = (None if not status else list(kinds.OPEN_ITEM_STATUSES)
                    if status == "unfinished" else [status])
        if status == "unfinished":
            kind = kind or "item"  # "still to do" is the backlog's: never a rule in force
        where = " WHERE " + " AND ".join(conditions)
        # Count and page share one snapshot, even while an agent writes new memories. The
        # kind counts ignore the kind and status filters (they narrow one tab), so every
        # tab shows what it would hold.
        cur.execute("WITH matches AS (" + _SELECT + where + "), "
                    "visible AS (SELECT * FROM matches WHERE (%s::text IS NULL OR kind=%s) "
                    "AND (%s::text[] IS NULL OR status = ANY(%s))) "
                    "SELECT (SELECT count(*) FROM visible) AS total, "
                    f"coalesce((SELECT jsonb_agg(page ORDER BY {_SORTS[sort]}) FROM "
                    f"(SELECT * FROM visible ORDER BY {_SORTS[sort]} LIMIT %s OFFSET %s) page),"
                    "'[]') AS items, "
                    "coalesce((SELECT jsonb_object_agg(kind,n) FROM "
                    "(SELECT kind,count(*) AS n FROM matches GROUP BY kind) f),'{}') AS facets",
                    (*params, kind or None, kind or None, statuses, statuses, limit, offset))
        page = cur.fetchone()
        return {**page, "items": [_shown(r) for r in page["items"]], "offset": offset,
                "limit": limit}


def get_memory(memory_id: str) -> dict:
    with cursor() as cur:
        cur.execute(_select(body=True) + " WHERE m.id=%s", (_id(memory_id),))
        row = cur.fetchone()
        if not row:
            raise NotFound("memory not found")
        return _shown(row)


def get_item(memory_id: str) -> dict:
    """A version as the reader shows it: the row, its long body, and, while it is the
    live version, what the item adds (links to other items, how many versions)."""
    from . import items

    row = get_memory(memory_id)
    row["links"], row["versions"] = {}, None
    if row["expired_at"] is None:
        found = items.get([row["id"]], project=row["project"]).items
        if found:  # it may have been forgotten since the row was read
            row["links"], row["versions"] = found[0].links, found[0].versions
    else:
        # A version of an item merged away says where it went, so the reader can follow.
        with get_store().read() as tx:
            proj = tx.project(row["project"])
            into = proj and tx.link_target(proj["id"], row["item_no"], "merged_into")
        if into:
            row["links"] = {"merged_into": [refs.render(into)]}
    return row


# What an advisory note means to the person at the dashboard. The core's words tell an
# agent which call to make next; here the user is the one writing, through the dashboard's
# own controls. None: nothing for the user to do (a missing reason is the agent's to ask
# for, and the user is never asked to curate).
_DASHBOARD_WORDS = {
    "unkeyed": ("it has no key, so saving another one about the same thing adds a second "
                "entry instead of replacing this one"),
    "no_reason": None,
}


def in_dashboard_words(result: RememberResult) -> str | None:
    """A write's notes as the dashboard's user should read them."""
    words = [_DASHBOARD_WORDS.get(n.code, n.text) if n.code else n.text for n in result.notes]
    return "; ".join(w for w in words if w) or None


def open_item(project: str, ref: str, *, follow: bool = True) -> dict:
    """An item a link or a search names ('#12'): its live version, following merges.
    With ``follow=False`` an item merged into another opens as itself (its last version),
    so "merged into this #4" shows #4, not the item it went into."""
    from . import items

    if not follow:
        with get_store().read() as tx:
            project_id = taxonomy.require_project_row(tx, project)["id"]
            loc = refs.locate(tx, ref, project_id=project_id)
            versions = tx.item_versions(loc.project_id, loc.item_no)
        if not versions:
            raise NotFound(f"no item {ref} in this project")
        return get_item(versions[-1]["id"])
    result = items.get([ref], project=project)
    if result.errors:
        raise NotFound(result.errors[0]["error"])
    return get_item(result.items[0].id)


HISTORY_PAGE = 100


def _history_cursor(row: dict, merged: str) -> str:
    raw = json.dumps({"c": row["created_at"].isoformat(), "i": row["id"], "m": merged}).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _history_after(before: str) -> tuple[datetime, str, str]:
    try:
        data = json.loads(base64.urlsafe_b64decode(before + "=" * (-len(before) % 4)))
        return datetime.fromisoformat(data["c"]), _id(data["i"]), str(data["m"])
    except (ValueError, KeyError, TypeError, binascii.Error) as e:
        raise InvalidInput("not a history position this server returned") from e


def history(memory_id: str, before: str | None = None, paged: bool = False) -> dict | list:
    """An item's versions, newest first, a page at a time: ``versions``, and ``before``
    to pass for the older ones (None when there are none). Long-lived items outgrow one
    page, and merged items add their versions, so no page size can hold every history.

    Versions are never rewritten, so a page boundary holds as new versions arrive; an
    item merged in (or withdrawn) between pages changes older parts too, so a position
    carries the merged items it was made with and a different set is refused (Conflict),
    never served with a gap. Without ``paged`` the answer is the first page as a bare
    list, the shape a dashboard page loaded before paging still reads."""
    memory_id = _id(memory_id)
    get_memory(memory_id)
    at, last_id, made_with = _history_after(before) if before else (None, None, None)
    with cursor() as cur:
        # UNION de-duplicates IDs so a damaged link cycle cannot recurse forever. The
        # versions of items merged into this one belong to its history too (merging says
        # so), each marked with the item it came from; merges are followed as
        # refs.merged_in follows them, chains an older write left behind included. A
        # merged item has no status of its own any more, so its versions that changed
        # only that would read as repeats: each of its wordings shows once (compared with
        # its own previous version, so paging can't bring a repeat back).
        cur.execute("WITH RECURSIVE chain(id, supersedes_id, superseded_by_id) AS ("
                    "SELECT id,supersedes_id,superseded_by_id FROM fg_memories WHERE id=%s "
                    "UNION SELECT m.id,m.supersedes_id,m.superseded_by_id FROM fg_memories m "
                    "JOIN chain c ON m.id=c.supersedes_id OR m.id=c.superseded_by_id), "
                    "merged_items(project_id, item_no) AS ("
                    "SELECT l.project_id, l.from_item FROM fg_memories s JOIN fg_links l "
                    "ON l.project_id=s.project_id AND l.to_item=s.item_no "
                    "AND l.kind='merged_into' WHERE s.id=%s "
                    "UNION SELECT l.project_id, l.from_item FROM fg_links l JOIN merged_items i "
                    "ON l.project_id=i.project_id AND l.to_item=i.item_no "
                    "AND l.kind='merged_into'), "
                    "merged AS (SELECT v.id FROM fg_memories v JOIN merged_items i "
                    "ON v.project_id=i.project_id AND v.item_no=i.item_no), "
                    "versions AS (SELECT h.*, lag(h.content) OVER (PARTITION BY h.item_no "
                    "ORDER BY h.created_at, h.id) AS previous_content FROM ("
                    + _HISTORY_SELECT + " WHERE m.id IN (SELECT id FROM chain) "
                    "OR m.id IN (SELECT id FROM merged)) h) "
                    "SELECT *, (SELECT coalesce(string_agg(item_no::text, ',' ORDER BY item_no), "
                    "'') FROM merged_items) AS merged_set "
                    "FROM versions WHERE (merged_from IS NULL "
                    "OR previous_content IS DISTINCT FROM content) "
                    "AND (%s::timestamptz IS NULL OR created_at < %s::timestamptz "
                    "OR (created_at = %s::timestamptz AND id > %s)) "
                    "ORDER BY created_at DESC, id LIMIT %s",
                    (memory_id, memory_id, at, at, at, last_id, HISTORY_PAGE + 1))
        rows = [_shown(r) for r in cur.fetchall()]
    merged = rows[0]["merged_set"] if rows else made_with
    for r in rows:
        r.pop("previous_content", None)
        r.pop("merged_set", None)
    if before and merged != made_with:
        raise Conflict("This history changed while you were reading it: an item was merged "
                       "into it or withdrawn. Open it again to read it from the start.")
    more = len(rows) > HISTORY_PAGE
    rows = rows[:HISTORY_PAGE]
    if not paged and not before:
        return rows
    return {"versions": rows, "before": _history_cursor(rows[-1], merged) if more else None}


def connections(user_id: str) -> list[dict]:
    from . import oauth_state

    return oauth_state.list_connections(user_id)


def revoke_connection(user_id: str, client_id: str) -> dict:
    from . import oauth_state

    return oauth_state.revoke_connection(user_id, client_id)


def create_library_project(title: str, description: str = "", preset: str = "default") -> dict:
    title = title.strip()
    slug = taxonomy.slugify(title)
    with get_store().write() as tx:
        if taxonomy.get_project_row(tx, slug):
            raise InvalidInput("A project with this name already exists.")
        # Created from the default preset, so it has types to save to immediately.
        taxonomy.ensure_project_row(tx, slug, title, description.strip() or None, preset)
        return {"slug": slug, "title": title}


def workspace_usage() -> dict:
    """Current tenant's resource usage and Free-Beta quota caps for Dashboard display."""
    from ..config import get_settings
    from . import agent_keys

    settings = get_settings()
    with get_store().read() as tx:
        projects = tx.count_projects(exclude_slug=refs.GLOBAL_SLUG)
        memories = tx.count_live_memories()
    keys = len(agent_keys.list_keys(include_revoked=False))
    raw_cap = settings.quota_max_agent_keys
    key_cap = (min(agent_keys._MAX_ACTIVE_KEYS, raw_cap)
               if raw_cap > 0 else agent_keys._MAX_ACTIVE_KEYS)
    return {
        "projects": projects,
        "projects_limit": settings.quota_max_projects,
        "memories": memories,
        "memories_limit": settings.quota_max_memories,
        "agent_keys": keys,
        "agent_keys_limit": key_cap,
    }
