"""What each address of the HTTP interface takes, by field."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict

from ..models_writes import RememberEntry
from .http_calls import Count


class _Req(BaseModel):
    """A field an address has no use for is refused: ignored, the caller would believe it was
    kept."""

    model_config = ConfigDict(extra="forbid")


class _InAnArea(_Req):
    area: str | None = None

    def for_core(self, **which: Any) -> dict[str, Any]:
        """The fields by the names the core has for them."""
        given = self.model_dump(**which)
        area = given.pop("area", None)
        return {**given, "niche": area}


class ContextReq(_InAnArea):
    project: str | None = None
    type: str | None = None
    hint: str | None = None
    budget: Count | None = None


class RememberReq(RememberEntry, _InAnArea):
    """One entry's fields, or ``entries``."""

    model_config = ConfigDict(extra="forbid")

    project: str | None = None
    entries: list[RememberEntry] | None = None  # up to 25, each with its own result
    create_missing: bool = False


class ItemUpdateReq(_InAnArea):
    item: str  # '#12' (with project), 'global#12'
    project: str | None = None
    content: str | None = None
    title: str | None = None
    body: str | None = None
    metadata: dict | None = None
    fields: dict | None = None
    status: str | None = None
    merged_into: str | None = None
    origin: str | None = None
    subject: str | None = None  # the item's key
    said: str | None = None  # what the person wrote, word for word
    check_on: str | None = None  # the day to ask whether it still holds ('none': never)
    create_missing: bool = False


class ItemForgetReq(_Req):
    item: str
    project: str | None = None
    reason: str | None = None
    hard: bool = False


class ListReq(_InAnArea):
    project: str | None = None  # none: the projects
    kind: str | None = None
    type: str | None = None
    status: str | None = None
    agent: str | None = None
    since: str | None = None
    sort: str = "newest"
    group_by: str | None = None
    cursor: str | None = None
    budget: Count | None = None


class SearchReq(_InAnArea):
    project: str | None = None
    query: str
    kind: str | None = None
    type: str | None = None
    status: str | None = None
    include_superseded: bool = False
    limit: Count = 10


class GetReq(_Req):
    items: list[str]
    project: str | None = None
    history: bool = False
    budget: Count | None = None
    cursor: str | None = None


class CreateProjectReq(_Req):
    slug: str
    title: str | None = None
    description: str | None = None
    preset: str | None = None


class CreateTypeReq(_Req):
    project: str
    slug: str
    surfacing_policy: str = "on_query"
    merge_mode: str = "log"
    subject_keys: list[str] | None = None
    priority: int = 100
    digest_n: int = 5
    char_limit: int | None = None
    description: str | None = None
