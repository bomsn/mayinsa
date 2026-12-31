"""Pydantic models: the typed contract shared by every interface. Outputs are deliberately
small: the whole point of the service is to avoid dumping context."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Annotated, Any

from pydantic import (
    BaseModel,
    Field,
    PlainSerializer,
    SerializationInfo,
    SerializeAsAny,
    model_serializer,
)

from .core import kinds

# What the store calls a niche is an area to everybody who reads an answer.
AREA: Any = Field(None, serialization_alias="area")


def _said(code: str | None, info: SerializationInfo) -> str | None:
    return kinds.said(code) if info.by_alias else code


# A code of the store, in an answer the word for it.
Kind = Annotated[str, PlainSerializer(_said)]
Status = Annotated[str | None, PlainSerializer(_said)]

# Enums (mirror the DB CHECK constraints)


class SurfacingPolicy(str, Enum):
    always = "always"
    digest = "digest"
    on_query = "on_query"
    reference = "reference"


class MergeMode(str, Enum):
    canonical = "canonical"
    log = "log"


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


# --------------------------------------------------------------------------- #
# Compact read shapes
# --------------------------------------------------------------------------- #


class MemoryItem(BaseModel):
    """The atomic unit shown to an agent: id + type + a paste-ready one-liner."""

    id: str  # this version; any version id still names the item
    item: str | None = None  # the stable item reference ('#42', or 'global#7' from elsewhere)
    type: str
    text: str
    title: str | None = None  # what stands in for the text where there is no room for it
    niche: str | None = AREA
    score: float | None = None  # only on ranked matches
    # Provenance of this version, so a reader can weigh the entry: who declared it
    # (origin), when it was saved, through which client, and whether a body (a rule's
    # reason) is stored. Left out when unknown.
    origin: str | None = None
    saved_at: datetime | None = None
    client: str | None = None
    agent: str | None = None
    body_chars: int | None = None

    @model_serializer(mode="wrap")
    def _without_unknown_provenance(self, handler: Any) -> dict[str, Any]:
        data = handler(self)
        for key in ("origin", "saved_at", "client", "agent", "body_chars", "title"):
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
    kind: Annotated[str | None, PlainSerializer(_said)] = None  # one of ``kinds.KINDS``
    keys: list[str] = Field(default_factory=list)  # the metadata a rule's key is made of


class Catalog(BaseModel):
    """Advertises what exists so the agent can drill down without a search."""

    niches: list[CatalogNiche] = Field(default_factory=list, serialization_alias="areas")
    types: list[CatalogType] = Field(default_factory=list)
    hints: list[str] = Field(default_factory=list)


class ContextScope(BaseModel):
    project: str
    niche: str | None = AREA
    type: str | None = None


class RuleTitle(BaseModel):
    """A rule in force that a pack has no room to show in full."""

    item: str
    id: str
    title: str  # the writer's own, else the first words of the rule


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
    held_back: int = 0  # rules in force without room to be shown in full
    unnamed: int = 0  # ...of which not even by title: this project's
    unnamed_global: int = 0  # ...and the global ones
    hint: str | None = None


class RuleRoom(BaseModel):
    """How the rules in force reach an agent working in one place."""

    applies: int  # the project's own and the global ones together
    shared: int  # of those, the global ones
    in_full: int
    by_title: int
    unnamed: int  # past the room for titles too: the agent is told only how many
    full: int  # percent of the room for the project's rules in full


class Section(BaseModel):
    """What an extension adds to a pack, to one item or to the answer to a save
    (``extensions.Extension``): in lines for an app, as entries for a program."""

    name: str
    entries: list[SerializeAsAny[BaseModel]] = Field(default_factory=list)
    omitted: int = 0  # how many more there are
    lines: list[str] = Field(default_factory=list, exclude=True)  # its heading first
    hint: str | None = None  # one line among the notes
    once: bool = False  # as true of a whole call as of one save in it: a batch hears it once


class ContextPack(BaseModel):
    """The primary push output. Compact by construction."""

    scope: ContextScope
    pinned: list[MemoryItem] = Field(default_factory=list)
    titles: list[RuleTitle] = Field(default_factory=list)  # every other rule in force
    digests: list[DigestBlock] = Field(default_factory=list)
    matches: list[MemoryItem] = Field(default_factory=list)
    references: list[MemoryItem] = Field(default_factory=list)
    sections: list[Section] = Field(default_factory=list)  # what an extension adds here
    catalog: Catalog = Field(default_factory=Catalog)
    meta: ContextMeta

    @model_serializer(mode="wrap")
    def _without_empty_parts(self, handler: Any) -> dict[str, Any]:
        return {k: v for k, v in handler(self).items() if v or k != "sections"}


# --------------------------------------------------------------------------- #
# Complete reads: list / rank / search / get
# --------------------------------------------------------------------------- #


class ListedItem(BaseModel):
    """One item as list/rank/search found it: the structured form of a page line."""

    item: str
    item_no: int
    id: str  # the version shown (the live one, unless a superseded search hit)
    type: str
    kind: Kind
    status: Status = None
    summary: str
    niche: str | None = AREA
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
    tag: str | None = None  # a few words an extension has about it
    live: bool = True
    changed: bool = False  # changed after this listing's first page; listed (again) at the end

    @model_serializer(mode="wrap")
    def _without_an_empty_tag(self, handler: Any) -> dict[str, Any]:
        return {k: v for k, v in handler(self).items() if k != "tag" or v is not None}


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
    status: Status = None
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
    kind: Kind
    niche: str | None = AREA
    status: Status = None
    origin: str | None = None
    created_by: str | None = None
    client: str | None = None
    agent: str | None = None
    title: str | None = None
    summary: str
    body: str | None = None
    said: str | None = None  # the person's own words, and the day they were first kept
    said_at: datetime | None = None
    fields: dict[str, Any] = Field(default_factory=dict)
    roi: float | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    key: str | None = None  # the canonical subject a later write with the same key replaces
    external_id: str | None = None
    check_on: str | None = None  # the day the person is asked whether it still holds
    created_at: datetime  # first version
    updated_at: datetime  # live version
    touched_at: datetime
    versions: int
    followed_to: str | None = None
    links: dict[str, list[str]] = Field(default_factory=dict)
    sections: list[Section] = Field(default_factory=list)  # what an extension knows about it
    history: list[VersionInfo] | None = None
    # A history longer than the answer's budget shows its newest versions; the older
    # ones are counted here and continue with ``history_cursor``. ``continued``: this
    # answer is such a continuation, so it repeats the item's head, not its text.
    history_omitted: int = 0
    history_cursor: str | None = None
    continued: bool = False

    @model_serializer(mode="wrap")
    def _without_empty_sections(self, handler: Any) -> dict[str, Any]:
        return {k: v for k, v in handler(self).items() if v or k != "sections"}


class GetResult(BaseModel):
    items: list[ItemDetail] = Field(default_factory=list)
    errors: list[dict[str, str]] = Field(default_factory=list)  # {ref, error} per miss
    # references (as the caller named them) whose items didn't fit the budget; items
    # are never cut, so these are read with another get
    not_shown: list[str] = Field(default_factory=list)
