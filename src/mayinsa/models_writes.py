"""What a write is given and what it answers."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field, computed_field, model_validator

from .models import Section


class WriteStatus(str, Enum):
    stored = "stored"
    deduped = "deduped"
    updated = "updated"
    rejected = "rejected"


class WriteNote(BaseModel):
    """Something a write's caller should know or act on. An advisory note (what the write
    lacked) carries a ``code``, so an interface with its own controls can say it in its
    own words; the text is written for an agent's next call."""

    # 'unkeyed' | 'no_reason' | 'no_title' | 'no_words' | 'text_stays', or the name of an
    # extension's section
    code: str | None = None
    text: str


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
    """One entry of a batch write: what an entry may say about itself (``batch.ENTRY_FIELDS``).
    Other keys pass through, so the core rejects that entry by name instead of silently
    dropping what the caller meant to say."""

    model_config = {"extra": "allow"}

    type: str | None = None  # required; checked per entry, so one bad entry sinks no other
    content: str | None = None
    area: str | None = None
    metadata: dict[str, Any] | None = None
    subject: str | None = None
    external_id: str | None = None
    title: str | None = None
    body: str | None = None
    fields: dict[str, Any] | None = None
    status: str | None = None
    origin: str | None = None
    supersedes: str | None = None
    check_on: str | None = None
    said: str | None = None


class RememberResult(BaseModel):
    model_config = {"extra": "forbid"}

    status: WriteStatus
    id: str | None = None  # the version written or matched
    item: str | None = None  # the stable item reference ('#42'), shared by every version
    reason: str | None = None  # populated when status == rejected
    superseded_id: str | None = None  # populated when status == updated
    replaced: str | None = None  # what an update replaced ('#42: <summary>'), so a wrong
    #                              key match is visible to the caller and can be undone
    # a keyed replacement that lived in another area
    moved_from_niche: str | None = Field(None, serialization_alias="moved_from_area")
    followed_to: str | None = None  # the reference resolved to a newer version/merged item
    similar: list[SimilarItem] = Field(default_factory=list)
    notes: list[WriteNote] = Field(default_factory=list)
    sections: list[Section] = Field(default_factory=list)  # what an extension adds here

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
