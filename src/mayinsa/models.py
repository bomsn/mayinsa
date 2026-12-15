"""Pydantic models: the typed contract shared by every interface.

These describe inputs and the compact outputs. Outputs are deliberately small —
the whole point of the service is to avoid dumping context.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field, computed_field, model_serializer, model_validator

# --------------------------------------------------------------------------- #
# Enums (mirror the DB CHECK constraints)
# --------------------------------------------------------------------------- #


class SurfacingPolicy(str, Enum):
    always = "always"
    digest = "digest"
    on_query = "on_query"
    reference = "reference"


class MergeMode(str, Enum):
    canonical = "canonical"
    log = "log"


class WriteStatus(str, Enum):
    stored = "stored"
    deduped = "deduped"
    updated = "updated"
    rejected = "rejected"


# --------------------------------------------------------------------------- #
# Taxonomy
# --------------------------------------------------------------------------- #


class Project(BaseModel):
    id: str
    slug: str
    title: str | None = None
    description: str | None = None


class Niche(BaseModel):
    id: str
    project_id: str
    slug: str
    title: str | None = None
    description: str | None = None


class MemoryType(BaseModel):
    id: str
    project_id: str
    slug: str
    title: str | None = None
    description: str | None = None
    surfacing_policy: SurfacingPolicy = SurfacingPolicy.on_query
    merge_mode: MergeMode = MergeMode.log
    subject_keys: list[str] = Field(default_factory=list)
    priority: int = 100
    digest_n: int = 5
    char_limit: int | None = None
    content_schema: dict[str, Any] | None = None


# --------------------------------------------------------------------------- #
# Writes
# --------------------------------------------------------------------------- #


class SimilarItem(BaseModel):
    """An existing item that restates the write in other words: merge it if it's the same."""

    item: str
    summary: str
    similarity: float
    origin: str | None = None  # provenance, as on every line an agent reads
    saved_at: datetime | None = None
    client: str | None = None
    agent: str | None = None


class RememberEntry(BaseModel):
    """One entry of a batch write: what an entry may say about itself (``memories.ENTRY_FIELDS``).
    Other keys pass through, so the core rejects that entry by name instead of silently
    dropping what the caller meant to say."""

    model_config = {"extra": "allow"}

    type: str | None = None  # required; checked per entry, so one bad entry sinks no other
    content: str | None = None
    niche: str | None = None
    metadata: dict[str, Any] | None = None
    subject: str | None = None
    external_id: str | None = None
    body: str | None = None
    fields: dict[str, Any] | None = None
    status: str | None = None
    origin: str | None = None
    supersedes: str | None = None


class WriteNote(BaseModel):
    """Something a write's caller should know or act on. An advisory note (what the write
    lacked) carries a ``code``, so an interface with its own controls can say it in its
    own words; the text is written for an agent's next call."""

    code: str | None = None  # 'unkeyed' | 'no_reason' for advisory notes
    text: str


class RememberResult(BaseModel):
    model_config = {"extra": "forbid"}

    status: WriteStatus
    id: str | None = None  # the version written or matched
    item: str | None = None  # the stable item reference ('#42'), shared by every version
    reason: str | None = None  # populated when status == rejected
    superseded_id: str | None = None  # populated when status == updated
    replaced: str | None = None  # what an update replaced ('#42: <summary>'), so a wrong
    #                              key match is visible to the caller and can be undone
    moved_from_niche: str | None = None  # a keyed replacement that lived in another niche
    followed_to: str | None = None  # the reference resolved to a newer version/merged item
    similar: list[SimilarItem] = Field(default_factory=list)
    notes: list[WriteNote] = Field(default_factory=list)

    @computed_field
    @property
    def note(self) -> str | None:
        """The notes as one line, the way an agent reads them."""
        return "; ".join(n.text for n in self.notes) or None

    @model_validator(mode="before")
    @classmethod
    def _note_is_computed(cls, data: Any) -> Any:
        """``note`` is derived from ``notes``: a dumped result reads back (its ``note``
        is dropped), and a bare ``note`` becomes a note, never silently lost."""
        if isinstance(data, dict) and "note" in data:
            data = dict(data)
            note = data.pop("note")
            if note and not data.get("notes"):
                data["notes"] = [{"text": note}]
        return data

    def as_legacy(self) -> dict[str, Any]:
        """What the deprecated tools and routes have always answered: their keys, and a
        note made of situational notes only (advisory notes came with the new tools)."""
        out = self.model_dump(exclude={"notes": True,
                                       "similar": {"__all__": {"origin", "saved_at", "client",
                                                               "agent"}}})
        out["note"] = "; ".join(n.text for n in self.notes if n.code is None) or None
        return out


# --------------------------------------------------------------------------- #
# Compact read shapes
# --------------------------------------------------------------------------- #


class MemoryItem(BaseModel):
    """The atomic unit shown to an agent: id + type + a paste-ready one-liner."""

    id: str  # this version; any version id still names the item
    item: str | None = None  # the stable item reference ('#42', or 'global#7' from elsewhere)
    type: str
    text: str
    niche: str | None = None
    score: float | None = None  # only on ranked matches
    # Provenance of this version, so a reader can weigh the entry: who declared it
    # (origin), when it was saved, through which client, and whether a body (a rule's
    # reason) is stored. Left out when unknown, which keeps the deprecated recall's shape.
    origin: str | None = None
    saved_at: datetime | None = None
    client: str | None = None
    agent: str | None = None
    body_chars: int | None = None

    @model_serializer(mode="wrap")
    def _without_unknown_provenance(self, handler: Any) -> dict[str, Any]:
        data = handler(self)
        for key in ("origin", "saved_at", "client", "agent", "body_chars"):
            if data.get(key) is None:
                data.pop(key, None)
        return data


class DigestBlock(BaseModel):
    type: str
    n: int
    total: int
    items: list[MemoryItem]


class CatalogNiche(BaseModel):
    slug: str
    memories: int


class CatalogType(BaseModel):
    slug: str
    policy: str
    count: int
    description: str | None = None  # what belongs in this type — placement guidance
    kind: str | None = None  # rule | record | item | note | pointer
    keys: list[str] = Field(default_factory=list)  # the metadata a rule's key is made of


class Catalog(BaseModel):
    """Advertises what exists so the agent can drill down without a search."""

    niches: list[CatalogNiche] = Field(default_factory=list)
    types: list[CatalogType] = Field(default_factory=list)
    hints: list[str] = Field(default_factory=list)


class ContextScope(BaseModel):
    project: str
    niche: str | None = None
    type: str | None = None


class ContextMeta(BaseModel):
    returned: int
    truncated: bool
    budget_tokens: int  # for records, references and matches; rules have their own caps
    used_tokens: int  # of the budget, by records, references and matches
    rendered_tokens: int = 0  # the whole pack as an agent reads it (compact text)
    pinned_max_rules: int  # the project rules' cap (they never share the budget)
    pinned_max_chars: int
    pinned_global_max_rules: int = 0  # the global rules' own cap
    pinned_global_max_chars: int = 0
    held_back: int = 0  # rules in force a cap left out (named in a hint)
    hint: str | None = None


class ContextPack(BaseModel):
    """The primary push output. Compact by construction."""

    scope: ContextScope
    pinned: list[MemoryItem] = Field(default_factory=list)
    digests: list[DigestBlock] = Field(default_factory=list)
    matches: list[MemoryItem] = Field(default_factory=list)
    references: list[MemoryItem] = Field(default_factory=list)
    board: list[BoardItem] = Field(default_factory=list)
    board_omitted: int = 0
    handoffs: list[HandoffNote] = Field(default_factory=list)
    handoffs_omitted: int = 0
    catalog: Catalog = Field(default_factory=Catalog)
    meta: ContextMeta

    @model_serializer(mode="wrap")
    def _without_empty_board(self, handler: Any) -> dict[str, Any]:
        data = handler(self)
        if not data.get("board") and not data.get("board_omitted"):
            data.pop("board", None)
            data.pop("board_omitted", None)
        if not data.get("handoffs") and not data.get("handoffs_omitted"):
            data.pop("handoffs", None)
            data.pop("handoffs_omitted", None)
        return data


class RecallResult(BaseModel):
    scope: ContextScope
    query: str | None = None
    results: list[MemoryItem] = Field(default_factory=list)
    returned: int = 0
    limit: int = 10
    more: bool = False


class ClaimHit(BaseModel):
    id: str
    item: str | None = None  # a superseded hit's item is the live one that replaced it
    date: str | None = None
    platform: str | None = None
    claim: str
    number: str | None = None
    similarity: float
    status: str  # active | superseded


class FindClaimsResult(BaseModel):
    project: str
    topic: str
    claims: list[ClaimHit] = Field(default_factory=list)
    returned: int = 0
    threshold: float = 0.0
    includes_superseded: bool = False


# --------------------------------------------------------------------------- #
# Complete reads: list / rank / search / get
# --------------------------------------------------------------------------- #


class ListedItem(BaseModel):
    """One item as list/rank/search found it: the structured form of a page line."""

    item: str
    item_no: int
    id: str  # the version shown (the live one, unless a superseded search hit)
    type: str
    kind: str
    status: str | None = None
    summary: str
    niche: str | None = None
    fields: dict[str, Any] = Field(default_factory=dict)
    roi: float | None = None
    touched_at: datetime
    age_days: int
    stale: bool = False
    body_chars: int | None = None
    origin: str | None = None
    saved_at: datetime | None = None  # when this version was saved
    client: str | None = None
    agent: str | None = None
    similar: list[str] = Field(default_factory=list)  # live items it may duplicate
    board_tag: str | None = None  # compact active board state when claimed/blocked/in_progress
    live: bool = True
    changed: bool = False  # changed after this listing's first page; listed (again) at the end

    @model_serializer(mode="wrap")
    def _without_empty_board_tag(self, handler: Any) -> dict[str, Any]:
        data = handler(self)
        if data.get("board_tag") is None:
            data.pop("board_tag", None)
        return data


class ItemPage(BaseModel):
    """A page of a complete, counted listing. ``items`` is what the agent reads (one
    compact line each, columns per ``format``); follow ``next_cursor`` for the rest."""

    project: str
    total: int  # everything matching the filters, across all pages
    returned: int
    next_cursor: str | None = None
    format: str
    items: list[str] = Field(default_factory=list)
    groups: dict[str, int] | None = None  # counts per group over all pages
    hidden: dict[str, int] | None = None  # finished items left out by default, per status
    note: str | None = None
    entries: list[ListedItem] = Field(default_factory=list, exclude=True)  # in-process callers


class RankPage(ItemPage):
    by: str
    scored: int  # ranked first, highest first
    unscored: int  # listed after every scored item, never dropped
    stale_scores: int  # scored over 30 days ago; worth re-scoring


class SearchResult(BaseModel):
    project: str
    query: str
    returned: int
    more: bool = False  # more matches exist beyond `limit`
    format: str
    items: list[str] = Field(default_factory=list)
    entries: list[ListedItem] = Field(default_factory=list, exclude=True)


class VersionInfo(BaseModel):
    id: str
    summary: str
    status: str | None = None
    by: str | None = None
    origin: str | None = None
    client: str | None = None
    agent: str | None = None
    recorded_at: datetime
    live: bool
    # set on a version of another item merged into this one (its "#n"): a merge keeps
    # the merged text in the target's history, so such a version also carries its body
    # where the body changed (no other read reaches it: a reference to the merged item
    # leads to the target). Each wording of a merged item appears once. ``body`` is ""
    # on the version that cleared it, None where it is unchanged.
    merged_from: str | None = None
    body: str | None = None


class ItemDetail(BaseModel):
    item: str
    id: str  # the live version
    project: str
    type: str
    kind: str
    niche: str | None = None
    status: str | None = None
    origin: str | None = None
    created_by: str | None = None
    client: str | None = None
    agent: str | None = None
    summary: str
    body: str | None = None
    fields: dict[str, Any] = Field(default_factory=dict)
    roi: float | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    key: str | None = None  # the canonical subject a later write with the same key replaces
    external_id: str | None = None
    created_at: datetime  # first version
    updated_at: datetime  # live version
    touched_at: datetime
    versions: int
    followed_to: str | None = None
    links: dict[str, list[str]] = Field(default_factory=dict)
    board: BoardItem | None = None
    handoffs: list[HandoffNote] = Field(default_factory=list)
    history: list[VersionInfo] | None = None
    # A history longer than the answer's budget shows its newest versions; the older
    # ones are counted here and continue with ``history_cursor``. ``continued``: this
    # answer is such a continuation, so it repeats the item's head, not its text.
    history_omitted: int = 0
    history_cursor: str | None = None
    continued: bool = False

    @model_serializer(mode="wrap")
    def _without_empty_board(self, handler: Any) -> dict[str, Any]:
        data = handler(self)
        if data.get("board") is None:
            data.pop("board", None)
        if not data.get("handoffs"):
            data.pop("handoffs", None)
        return data


class GetResult(BaseModel):
    items: list[ItemDetail] = Field(default_factory=list)
    errors: list[dict[str, str]] = Field(default_factory=list)  # {ref, error} per miss
    # references (as the caller named them) whose items didn't fit the budget; items
    # are never cut, so these are read with another get
    not_shown: list[str] = Field(default_factory=list)


class MemoryRecord(BaseModel):
    """Full record for update/inspection surfaces (not used in the push path)."""

    id: str
    project_id: str
    niche_id: str | None
    type_id: str
    subject: str | None
    content: str
    metadata: dict[str, Any]
    salience: float
    tier: str
    valid_from: datetime
    valid_to: datetime | None
    recorded_at: datetime
    expired_at: datetime | None
    created_at: datetime


# --------------------------------------------------------------------------- #
# Weekly proposals review
# --------------------------------------------------------------------------- #


class ProposalTarget(BaseModel):
    """An active rule that a proposed rule sits beside and will replace if put in force."""

    item: str
    id: str
    summary: str


class ProposalItem(BaseModel):
    """One proposed rule or read-only recent decision / dead end in a proposals digest."""

    id: str
    item: str
    item_no: int
    project: str
    project_title: str
    type: str
    type_title: str
    kind: str
    status: str | None = None
    niche: str | None = None
    department: str | None = None  # top-level niche segment, or None for project-wide
    summary: str
    body: str | None = None
    body_chars: int = 0
    subject: str | None = None
    origin: str | None = None
    client: str | None = None
    agent: str | None = None
    saved_at: datetime
    replaces: ProposalTarget | None = None


class ProposalsAgentGroup(BaseModel):
    agent: str | None = None
    items: list[ProposalItem] = Field(default_factory=list)


class ProposalsDepartmentGroup(BaseModel):
    department: str | None = None
    total: int = 0
    agents: list[ProposalsAgentGroup] = Field(default_factory=list)


class ProposalsDigest(BaseModel):
    """Windowed review of proposed rules, plus read-only recent decisions and dead ends."""

    project: str | None = None
    since: str
    since_at: datetime | None = None
    activity_since: str
    activity_since_at: datetime
    as_of: datetime
    total_proposed: int
    recent_proposed: int = 0  # proposed rules in the last 7d (always fresh even under since='all'/'30d')
    older_proposed: int
    all_proposed: int
    proposed_truncated: bool = False
    groups: list[ProposalsDepartmentGroup] = Field(default_factory=list)
    decisions_total: int = 0
    decisions_truncated: bool = False
    decisions: list[ProposalItem] = Field(default_factory=list)
    dead_ends_total: int = 0
    dead_ends_truncated: bool = False
    dead_ends: list[ProposalItem] = Field(default_factory=list)


# --------------------------------------------------------------------------- #
# Coordination board
# --------------------------------------------------------------------------- #


class BoardTrailEntry(BaseModel):
    """One recorded coordination step in an item's capped trail."""

    id: str
    action: str  # claim | takeover | stage | release | note
    stage: str | None = None
    blocked_on: str | None = None
    agent: str | None = None
    client: str | None = None
    origin: str
    summary: str
    at: datetime


class BoardItem(BaseModel):
    """Mutable coordination state of one live item (never a memory version)."""

    item: str
    item_no: int
    memory_id: str
    project: str
    type: str
    kind: str
    niche: str | None = None
    text: str
    item_status: str | None = None
    stage: str  # open | in_progress | blocked | done | dropped
    blocked_on: str | None = None  # '#n' or 'owner'
    holder: str | None = None
    claimed_at: datetime | None = None
    heartbeat_at: datetime | None = None
    lease_expires_at: datetime | None = None
    lease_ttl_seconds: int | None = None
    stale: bool = False
    stale_for_seconds: int | None = None
    remaining_seconds: int | None = None
    summary: str | None = None
    origin: str
    agent: str | None = None
    client: str | None = None
    updated_at: datetime
    trail: list[BoardTrailEntry] = Field(default_factory=list)


class BoardView(BaseModel):
    """Board snapshot for a project (or department)."""

    project: str
    niche: str | None = None
    as_of: datetime
    total: int
    active: int
    stale: int
    blocked: int
    items: list[BoardItem] = Field(default_factory=list)
    omitted: int = 0


class BoardActionResult(BaseModel):
    """Confirmation of a claim, takeover, stage change, release, or trail note."""

    action: str  # claim | takeover | renew | stage | release | note
    project: str
    item: str
    stage: str
    blocked_on: str | None = None
    holder: str | None = None
    took_over_from: str | None = None
    stale_for_seconds: int | None = None
    lease_minutes: int | None = None
    summary: str | None = None
    notes: list[WriteNote] = Field(default_factory=list)

    @computed_field
    @property
    def note(self) -> str | None:
        return "; ".join(n.text for n in self.notes) or None


# --------------------------------------------------------------------------- #
# Handoff notes
# --------------------------------------------------------------------------- #


class HandoffNote(BaseModel):
    """Short agent-to-agent handoff note (untrusted agent-origin data, never memory)."""

    id: str
    project: str
    item: str | None = None
    item_no: int | None = None
    niche: str | None = None
    from_agent: str | None = None
    to_agent: str | None = None
    origin: str
    client: str | None = None
    body: str
    created_at: datetime
    expires_at: datetime
    acked_at: datetime | None = None
    acked_by_agent: str | None = None
    expired: bool = False
    remaining_seconds: int | None = None


class HandoffList(BaseModel):
    """List of handoff notes for a project (or across active projects)."""

    project: str
    niche: str | None = None
    as_of: datetime
    total: int
    unread: int
    has_more: bool = False
    notes: list[HandoffNote] = Field(default_factory=list)


class HandoffActionResult(BaseModel):
    """Confirmation of sending or acknowledging a handoff note."""

    action: str  # send | ack
    project: str
    id: str
    item: str | None = None
    niche: str | None = None
    from_agent: str | None = None
    to_agent: str | None = None
    body: str | None = None
    expires_at: datetime | None = None
    acked_at: datetime | None = None
    already_acked: bool = False


ContextPack.model_rebuild()
ItemDetail.model_rebuild()
