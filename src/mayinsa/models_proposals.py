"""The weekly review of suggested rules, as data."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field

from .models import AREA, Kind, Status


class ProposalTarget(BaseModel):
    """An active rule that a proposed rule sits beside and will replace if put in force."""

    item: str
    id: str
    summary: str


class ProposalItem(BaseModel):
    """One suggested rule, or a read-only recent decision or failed idea."""

    id: str
    item: str
    item_no: int
    project: str
    project_title: str
    type: str
    type_title: str
    kind: Kind
    status: Status = None
    niche: str | None = AREA
    top_area: str | None = None  # None: it holds for the whole project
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


class ProposalsAreaGroup(BaseModel):
    area: str | None = None
    total: int = 0
    agents: list[ProposalsAgentGroup] = Field(default_factory=list)


class ProposalsDigest(BaseModel):
    """Windowed review of suggested rules, plus read-only recent decisions and failed ideas."""

    project: str | None = None
    since: str
    since_at: datetime | None = None
    activity_since: str
    activity_since_at: datetime
    as_of: datetime
    total_proposed: int = Field(serialization_alias="total_suggested")
    # in the last 7d (always fresh even under since='all'/'30d')
    recent_proposed: int = Field(0, serialization_alias="recent_suggested")
    older_proposed: int = Field(serialization_alias="older_suggested")
    all_proposed: int = Field(serialization_alias="all_suggested")
    proposed_truncated: bool = Field(False, serialization_alias="suggested_truncated")
    groups: list[ProposalsAreaGroup] = Field(default_factory=list)
    decisions_total: int = 0
    decisions_truncated: bool = False
    decisions: list[ProposalItem] = Field(default_factory=list)
    failed_ideas_total: int = 0
    failed_ideas_truncated: bool = False
    failed_ideas: list[ProposalItem] = Field(default_factory=list)
