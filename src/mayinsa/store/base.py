"""The storage seam: everything the core needs from a database, and nothing else.

The core (core/*) decides; a Store only reads and writes. Business rules (merge
decisions, hygiene, budgets, pack assembly, similarity thresholds) live above this
line in plain Python, so every backend applies them identically. A backend implements
these methods in its own dialect. Postgres is the server store; a SQLite store for
zero-setup local use implements the same protocol.

Niche scope: for surfacing reads (pinned, references, digest) ``niche_ids`` is the path
plus its ancestors and always includes project-wide rows, so an EMPTY list means
project-wide only. For search reads (recent, text_search) ``None`` means the whole
project.

Rows are plain dicts. Ids are strings. A ``ReadTx`` is a read scope with NO snapshot
guarantee across statements (Postgres runs each in autocommit, so a read never idles
in a transaction on a shared server); don't rely on two reads seeing the same state. A
``WriteTx`` is one atomic transaction that commits when its context exits cleanly.
"""

from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, NamedTuple, Protocol

Row = dict[str, Any]


class ScoredId(NamedTuple):
    memory_id: str
    score: float  # normalized 0..1, comparable only within one result set


@dataclass(frozen=True)
class ItemScope:
    """The live items a listing covers: of these types (in these niches; None =
    anywhere), with a status among ``statuses`` (None = any, statusless included),
    none of ``not_statuses`` (statusless items always pass that one), optionally
    narrowed to one named ``agent`` and/or versions recorded at or after ``since``."""

    project_id: str
    type_ids: list[str]
    niche_ids: list[str] | None = None
    statuses: list[str] | None = None
    not_statuses: list[str] | None = None
    agent: str | None = None
    since: datetime | None = None
    root_only: bool = False  # when True, matches only project-wide rows (niche_id IS NULL)
    board_stage: str | None = None  # 'active' or one of open/in_progress/blocked/done/dropped
    claimed_by: str | None = None  # agent slug, 'stale', or 'any'
    stale_at: datetime | None = None  # anchored clock when claimed_by == 'stale'


class ReadTx(Protocol):
    # ---- taxonomy ----------------------------------------------------------
    def project(self, slug: str) -> Row | None: ...
    def projects_with_counts(self) -> list[Row]: ...
    def count_projects(self, *, exclude_slug: str = "global") -> int: ...
    def count_live_memories(self) -> int: ...
    def niche(self, project_id: str, path: str) -> Row | None: ...
    def niche_slugs(self, project_id: str) -> list[str]: ...
    def niche_ids(self, project_id: str, paths: list[str]) -> list[str]: ...
    def niche_children(self, project_id: str, parent: str | None, limit: int) -> list[Row]: ...
    def niches_with_counts(self, project_id: str) -> list[Row]: ...
    def type(self, project_id: str, slug: str) -> Row | None: ...
    def type_by_id(self, type_id: str) -> Row | None: ...
    def type_ids(self, project_id: str, *, policy: str | None = None,
                 slug: str | None = None, include_archived: bool = False) -> list[str]: ...
    def digest_types(self, project_id: str, slug: str | None) -> list[Row]: ...
    def types_with_counts(self, project_id: str) -> list[Row]: ...

    # ---- memory lookups ------------------------------------------------------
    def live_id_by_hash(self, dedup_hash: bytes, *, exclude_id: str | None = None) -> str | None: ...
    def live_id_by_external_id(self, project_id: str, type_id: str, external_id: str) -> str | None: ...
    def live_id_by_subject(self, type_id: str, subject: str, *,
                           exclude_id: str | None = None) -> str | None: ...
    def near_dup_candidates(self, project_id: str, type_id: str, niche_id: str | None,
                            content: str, limit: int) -> list[Row]:
        """Up to ``limit`` live, active rows in the (project, type, niche) bucket most
        similar to ``content`` (id, content, metadata), most similar first. The caller
        re-scores them, so a backend may approximate the ordering but must not drop the best."""
        ...

    # ---- items (a stable number shared by every version) ----------------------
    def version(self, memory_id: str) -> Row | None:
        """Any version, live or not: id, project_id, item_no, live."""
        ...
    def item_head(self, project_id: str, item_no: int) -> Row | None:
        """The item's live version (full row), or None if it has none."""
        ...
    def item_heads(self, project_id: str, item_nos: list[int]) -> dict[int, Row]:
        """Batch ``item_head`` for many item numbers in one project: ``item_no -> row``."""
        ...
    def proposal_counts(self, since: datetime | None, *,
                        project_id: str | None = None) -> tuple[int, int]:
        """``(total, recent)`` live proposed rules across non-archived projects (or one
        project), with ``recent`` counting versions saved at or after ``since``."""
        ...
    def link_target(self, project_id: str, item_no: int, kind: str) -> int | None:
        """The item this one links to with ``kind`` (e.g. merged_into), latest link first."""
        ...
    def similar_candidates(self, project_id: str, type_id: str, content: str,
                           limit: int) -> list[Row]:
        """Up to ``limit`` live rows of the type, in any niche, most similar to
        ``content`` first (id, item_no, content, niche_id, and the provenance). The caller
        re-scores them."""
        ...

    # ---- complete reads (the core decides the order; the store counts, sorts, pages) ----
    # An item row: id, item_no, type, kind, status, content, fields, niche, live,
    # touched_at (the later of its version's write and its last re-confirmation), and the
    # provenance every row shown to an agent carries: origin, client, saved_at (when this
    # version was written), body_chars (None without a body).
    def now(self) -> datetime:
        """The clock that stamps this store's rows. Compare stored times with this,
        never with the app's clock, which may run ahead of or behind the database's."""
        ...
    def listing_start(self) -> datetime:
        """A time no write still in flight can stamp a row before: now, or the start of
        the oldest open transaction of this service (a row's recorded_at is its writer's
        transaction start, so an uncommitted write can't land earlier than this)."""
        ...
    def project_by_id(self, project_id: str) -> Row | None: ...
    def type_rows(self, project_id: str) -> list[Row]:
        """Every type of the project, archived ones included (full rows)."""
        ...
    def niche_subtree_ids(self, project_id: str, path: str) -> list[str]:
        """The niche at ``path`` and every niche below it."""
        ...
    def item_tally(self, scope: ItemScope, field: str | None) -> list[Row]:
        """Counts of the items in scope, one row per (type_id, status, niche, agent,
        roi_scored, field_scored) with ``n``: every count a listing reports (total,
        hidden, groups, scored) comes from these, with no item read."""
        ...
    def item_rows(self, scope: ItemScope, *, changed: bool, began: datetime,
                  order: list[tuple[str, bool]], after: list | None, field: str | None,
                  limit: int) -> list[Row]:
        """Up to ``limit`` item rows in scope, touched before ``began`` (or, with
        ``changed``, at or after it), in ``order`` (names: item_no, touched, saved, unscored,
        score, group_type, group_kind, group_status, group_niche, group_agent; each with descending?),
        strictly after the key ``after`` (one value per order column). ``score`` is ROI
        or, with ``field``, that typed field (unscored rows read 0, after the scored)."""
        ...
    def scored_times(self, scope: ItemScope, field: str | None) -> list[str | None]:
        """``fields.scored_at`` of each scored item in scope (ROI, or ``field``)."""
        ...
    def merged_into(self, project_id: str, item_no: int) -> list[int]:
        """Items merged into this one (their merged_into link points here)."""
        ...
    def links_of(self, project_id: str, item_nos: list[int]) -> list[Row]:
        """Links touching the items: from_item, to_item, kind, from_live, to_live."""
        ...
    def item_versions(self, project_id: str, item_no: int) -> list[Row]:
        """Every version, oldest first: id, content, body, status, origin, created_by,
        client, agent, source, recorded_at, expired_at."""
        ...
    def niche_path(self, niche_id: str) -> str | None: ...

    # ---- surfacing reads -------------------------------------------------------
    # pinned / global_pinned: rules in force with the provenance (above) and what ordering
    # needs: id, item_no, type, content, niche, priority (the type's), salience, valid_from.
    # references / digest rows carry the provenance too.
    def pinned(self, project_id: str, niche_ids: list[str], type_slug: str | None) -> list[Row]: ...
    def global_pinned(self, global_slug: str) -> list[Row]: ...
    def proposed_rules(self, project_id: str, niche_ids: list[str],
                       type_slug: str | None) -> list[int]:
        """Item numbers of always-on rules in scope (of that type) waiting as 'proposed'."""
        ...
    def item_counts(self, project_id: str, open_statuses: list[str],
                    stale_statuses: list[str], stale_before: datetime) -> Row:
        """Live items (kind 'item'): ``open`` with one of ``open_statuses``, and of those
        ``stale``: one of ``stale_statuses`` untouched since ``stale_before``."""
        ...
    def references(self, project_id: str, niche_ids: list[str], type_slug: str | None,
                   limit: int) -> list[Row]: ...
    def digest(self, type_id: str, niche_ids: list[str], n: int) -> tuple[list[Row], int]: ...
    def digests(self, type_limits: list[tuple[str, int]],
                niche_ids: list[str]) -> dict[str, tuple[list[Row], int]]: ...
    def recent(self, project_id: str, niche_ids: list[str] | None, type_ids: list[str],
               limit: int) -> list[Row]: ...
    def hydrate(self, memory_ids: list[str]) -> dict[str, Row]:
        """Item rows (see above) for the given version ids, live or not."""
        ...
    def text_search(self, project_id: str, niche_ids: list[str] | None, type_ids: list[str],
                    query: str, limit: int, *, include_superseded: bool = False,
                    statuses: list[str] | None = None) -> list[ScoredId]:
        """Ranked matches on the summary, and on the body at half weight; live only
        unless ``include_superseded`` (then also old versions of items that still live
        or were merged, never of forgotten ones); only ``statuses`` when given. Scores
        order results; they are never a threshold."""
        ...
    def child_niche_pins(self, project_id: str, niche_path: str | None, limit: int) -> list[Row]: ...
    def claim_candidates(self, project_id: str, type_ids: list[str], topic: str, *,
                         include_superseded: bool, limit: int) -> list[Row]: ...

    # ---- whole projects (export/import, core/transfer.py) -----------------------
    # Rows hold the columns named in store/sql.py (PROJECT_COLUMNS ...), archived and
    # expired rows included; ids are strings, times aware UTC.
    def all_projects(self) -> list[Row]: ...
    def niche_rows(self, project_id: str) -> list[Row]: ...
    def version_rows(self, project_id: str) -> list[Row]:
        """Every version of every item, live, superseded, merged or forgotten."""
        ...
    def link_rows(self, project_id: str) -> list[Row]: ...
    def holds_memories(self, project_id: str) -> bool:
        """Any version or link at all, live or not."""
        ...
    def applied_data_steps(self) -> list[str]:
        """Ids of the post-deploy steps this store's ledger records as applied."""
        ...
    def ids_in_use(self, ids: list[str]) -> dict[str, str]:
        """Which of these UUIDs a row already has: id -> 'project', 'niche', 'type' or
        'version'."""
        ...

    # ---- coordination board (mutable fg_board + fg_board_trail) -----------------
    def board_row(self, project_id: str, item_no: int) -> Row | None:
        """The item's board row, or None when it has never been placed on the board."""
        ...
    def board_rows_for_items(self, project_id: str, item_nos: list[int]) -> dict[int, Row]:
        """Batch ``board_row`` for many item numbers in one project: ``item_no -> row``."""
        ...
    def board_list(self, project_id: str, *, niche_ids: list[str] | None = None,
                   include_project_wide: bool = True, stage: str | None = None,
                   holder: str | None = None, stale_at: datetime | None = None,
                   include_done: bool = False, limit: int | None = None) -> list[Row]:
        """Board rows joined to their live active memory heads in non-archived projects,
        ordered newest-updated first with item_no tie-break."""
        ...
    def board_counts(self, *, project_id: str | None = None,
                     niche_ids: list[str] | None = None,
                     now: datetime | None = None) -> dict[str, int]:
        """Counts across live active items: ``{'active', 'stale', 'blocked'}``."""
        ...
    def board_trail(self, project_id: str, item_no: int, limit: int = 10) -> list[Row]:
        """Up to ``limit`` newest trail rows for ``(project_id, item_no)``, newest first."""
        ...
    def board_trails_for_items(self, project_id: str, item_nos: list[int],
                               limit: int = 10) -> dict[int, list[Row]]:
        """Batch ``board_trail`` for many items in one query: ``item_no -> [rows]``."""
        ...

    # ---- handoff notes (operational fg_notes) -----------------------------------
    def note_by_id(self, note_id: str) -> Row | None:
        """One handoff note row (joined with project slug and optional niche slug)."""
        ...
    def notes_list(
        self, project_id: str, *, niche_ids: list[str] | None = None,
        include_project_wide: bool = True, item_no: int | None = None,
        to_agent: str | None = None, from_agent: str | None = None,
        for_recipient: str | None = None, only_unaddressed: bool = False,
        now: datetime, include_acked: bool = False, include_expired: bool = False,
        limit: int = 50,
    ) -> list[Row]:
        """Handoff notes in ``project_id`` ordered ``created_at DESC, id DESC``.

        When ``for_recipient`` is set, returns notes addressed to that agent OR unaddressed
        (``to_agent IS NULL``). When ``only_unaddressed`` is True, returns only notes with
        ``to_agent IS NULL``. ``to_agent`` matches an exact target handle.
        """
        ...
    def notes_counts(
        self, *, project_id: str | None = None, niche_ids: list[str] | None = None,
        now: datetime | None = None,
    ) -> dict[str, int]:
        """Unread, non-expired handoff note count: ``{'unread': N}``."""
        ...


class WriteTx(ReadTx, Protocol):
    def lock_live(self, memory_id: str) -> Row | None:
        """The live row, locked against concurrent writers for this transaction."""
        ...
    def lock_item_head(self, project_id: str, item_no: int) -> Row | None:
        """The item's live version, locked against concurrent writers."""
        ...
    def item_version_ids(self, project_id: str, item_no: int) -> list[str]: ...
    def add_link(self, project_id: str, from_item: int, to_item: int, kind: str,
                 created_by: str | None) -> None: ...
    def repoint_merges(self, project_id: str, old_target: int, new_target: int) -> None:
        """Items merged into ``old_target`` now point at ``new_target`` directly."""
        ...
    def unlink(self, project_id: str, from_item: int, kind: str) -> None: ...
    def drop_links(self, project_id: str, item_nos: list[int]) -> None:
        """Every link from or to these items (they are being purged)."""
        ...
    def insert_project(self, slug: str, title: str | None, description: str | None,
                       metadata: dict[str, Any]) -> Row | None:
        """The new project, or None when the slug exists (or a concurrent writer took it)."""
        ...
    def ensure_niche(self, project_id: str, slug: str) -> Row: ...
    def insert_type(self, project_id: str, slug: str, *, kind: str, title: str | None,
                    description: str | None, surfacing_policy: str, merge_mode: str, subject_keys: list[str],
                    priority: int, digest_n: int, char_limit: int | None,
                    content_schema: dict[str, Any] | None) -> Row: ...
    def insert_memory(self, **fields: Any) -> Row:
        """Insert the first version of a NEW item; returns ``id``, ``item_no``, ``valid_from``."""
        ...
    def supersede(self, old_id: str, **fields: Any) -> Row:
        """Expire ``old_id`` and insert its successor as the next version of the same
        item, linked both ways. Returns ``id`` and ``item_no`` of the new version."""
        ...
    def bump_salience(self, memory_id: str) -> None:
        """A re-confirmation without a new version: raise salience, mark it touched."""
        ...
    def soft_forget(self, memory_id: str) -> str | None: ...
    def memory_ref(self, memory_id: str) -> Row | None:
        """Any version, live or not: id, project_id, type_id."""
        ...
    def delete_memory(self, memory_id: str) -> None: ...
    def audit(self, memory_id: str, action: str, actor: str | None, detail: dict) -> None: ...
    def archive_expired(self, older_than_days: int) -> int: ...

    # ---- restoring an export (core/transfer.py only) ----------------------------
    def lock_project(self, slug: str) -> Row | None:
        """The project, locked: no other writer adds a niche, type, version or item
        number to it until this transaction ends."""
        ...
    def drop_empty_project(self, project_id: str) -> None:
        """Delete a project that holds no versions or links, with its niches and types,
        so an import can recreate it with the file's ids."""
        ...
    def restore_project(self, row: Row) -> None:
        """Insert the project exactly as ``row`` says, its id included."""
        ...
    def restore_niche(self, row: Row) -> None: ...
    def restore_type(self, row: Row) -> None: ...
    def restore_versions(self, versions: list[tuple[Row, bytes]]) -> None:
        """Insert versions exactly as each row says (id, item number, times,
        provenance), with its dedup hash, every predecessor before its successors;
        ``superseded_by_id`` is left for ``set_successors``. A bulk load: the store may
        size itself for it."""
        ...
    def set_successors(self, pairs: list[tuple[str, str]]) -> None:
        """(version id, the id of the version that superseded it)."""
        ...
    def restore_links(self, project_id: str, links: list[Row]) -> None: ...

    # ---- coordination board writes ----------------------------------------------
    def lock_board_row(self, project_id: str, item_no: int) -> Row | None:
        """The item's board row, locked against concurrent writers for this transaction."""
        ...
    def upsert_board(
        self, project_id: str, item_no: int, *, stage: str, blocked_on: str | None,
        holder: str | None, claimed_at: datetime | None, heartbeat_at: datetime | None,
        lease_expires_at: datetime | None, lease_ttl_seconds: int | None,
        summary: str | None, updated_by_agent: str | None, updated_by_actor: str | None,
        updated_by_client: str | None, updated_origin: str,
    ) -> Row:
        """Insert or update the mutable board state for ``(project_id, item_no)``."""
        ...
    def append_board_trail(
        self, project_id: str, item_no: int, *, action: str, stage: str | None,
        blocked_on: str | None, agent: str | None, actor: str | None, client: str | None,
        origin: str, summary: str, max_entries: int = 10,
    ) -> Row:
        """Append one trail entry and prune older entries past ``max_entries``."""
        ...
    def delete_board(self, project_id: str, item_nos: list[int], *,
                     include_trail: bool = False) -> None:
        """Remove board state for ``item_nos`` (and trail rows when purging an item)."""
        ...
    def repoint_board_blocker(self, project_id: str, old_item_no: int,
                              new_item_no: int | None) -> None:
        """Update ``fg_board.blocked_on = '#old'`` to ``'#new'`` (on merge, clearing
        self-block) or ``NULL`` (on forget/purge)."""
        ...

    # ---- handoff note writes ----------------------------------------------------
    def lock_notes_project(self, project_id: str) -> None:
        """Serialize handoff-note rate-limit/cap checks within ``project_id`` without
        contending on ``fg_projects``."""
        ...
    def lock_tenant_quota(self, tenant_id: str) -> None:
        """Serialize project/memory quota checks per tenant on shared Postgres."""
        ...
    def count_recent_notes(self, project_id: str, *, from_agent: str | None,
                           from_actor: str | None, since: datetime) -> int:
        """Count notes sent by this caller in ``project_id`` since ``since`` (rate limit)."""
        ...
    def count_active_notes(self, project_id: str, *, now: datetime) -> int:
        """Count unread, non-expired notes currently active in ``project_id``."""
        ...
    def insert_note(
        self, project_id: str, *, item_no: int | None, niche_id: str | None,
        from_agent: str | None, from_actor: str | None, from_client: str | None,
        origin: str, to_agent: str | None, body: str, expires_at: datetime,
    ) -> Row:
        """Insert a handoff note and return the stored row."""
        ...
    def ack_note(
        self, note_id: str, *, acked_by_agent: str | None,
        acked_by_actor: str | None, acked_origin: str,
    ) -> Row | None:
        """Atomically mark an unacked note acknowledged; returns the updated row or None."""
        ...
    def ack_item_notes(
        self, project_id: str, item_no: int, *, acked_by_agent: str | None,
        acked_by_actor: str | None, acked_origin: str,
    ) -> int:
        """Mark unread notes attached to ``(project_id, item_no)`` acked (on soft forget)."""
        ...
    def repoint_item_notes(self, project_id: str, old_item_no: int,
                           new_item_no: int) -> int:
        """Move item-attached notes from ``old_item_no`` to ``new_item_no`` on merge."""
        ...
    def delete_item_notes(self, project_id: str, item_nos: list[int]) -> int:
        """Hard-delete all handoff notes attached to ``item_nos`` (on item purge)."""
        ...


class Store(Protocol):
    dialect: str

    def read(self) -> AbstractContextManager[ReadTx]: ...
    def snapshot(self) -> AbstractContextManager[ReadTx]:
        """A read in which every statement sees the same committed state (an export
        reads several tables, and a write between two of them must not tear it)."""
        ...
    def write(self) -> AbstractContextManager[WriteTx]: ...
    def is_retryable(self, exc: BaseException) -> bool:
        """A transient conflict (a concurrent writer won a race): retrying re-reads the
        committed state and resolves to deduped/updated."""
        ...
    def mark_surfaced(self, memory_ids: list[str]) -> None:
        """Bookkeeping: stamp when versions were last shown in a pack. Best effort: it
        skips rows a writer holds and rows stamped within the day, so a read never waits
        on it or churns rows on every call."""
        ...
    def renew_leases(self, agent: str, *, min_interval_seconds: int = 60) -> int:
        """Best-effort, non-blocking renewal of active (non-lapsed) board leases held by
        ``agent``, throttled to once per ``min_interval_seconds``. Never revives an
        already-lapsed lease (stale claims must be explicitly renewed or taken over)."""
        ...
