"""The scenario suite's one seam onto the product: the MCP tools, exactly as an agent
calls them and reads their answers.

Scenarios describe what an agent must be able to do (save a plan with its rationale,
list every open item, rank by ROI, edit by a stable id...). This adapter does each of
those through real ``tools/call`` requests at ``/mcp`` and reads back the compact text
the tools answer with, the way an agent does: an item number, a status, a cursor, a
note. Where the product has no tool for something it raises ``Unsupported`` instead of
approximating it, so a missing capability fails its scenario honestly.

Only the scenario's setup (a throwaway project and its types) uses the core directly;
that is the fixture, not the behaviour under test. Assertions about stored state use
``oracle`` (direct SQL), never this adapter, so the product is never graded by its own
tools.
"""

from __future__ import annotations

import atexit
import json
import re
import uuid
from dataclasses import dataclass, field
from typing import Any

from mayinsa.core import service
from mayinsa.core.ranking import estimate_tokens
from tests.sql import tx

# Scenario-level types -> the kind each one is in this build.
TYPES: dict[str, dict[str, Any]] = {
    "rule": dict(kind="rule", priority=90),
    "idea": dict(kind="item", priority=50),
    "record": dict(kind="record", priority=60, digest_n=5),
    "note": dict(kind="note", priority=40),
}

_SEARCH_MAX = 50
_STATUSES = "proposed|active|retired|open|parked|done|dropped|old-version"
# every line an agent reads ends with its provenance: '[user 2026-10-03 via claude-code]'
_PROV = (r" \[(?P<origin>user|user-verified|agent|import|system)"
         r"(?: (?P<saved>\d{4}-\d{2}-\d{2}))?(?: via (?P<client>[a-z0-9._-]+))?\]")
# '#142 idea open @gtm/reddit i4 e2 c3 roi 6 41d stale: summary [extras] [provenance]'
_LINE = re.compile(r"^(?P<item>(?:[\w-]+)?#\d+) (?P<type>\S+)(?: (?P<status>" + _STATUSES + r"))?"
                   r"(?: @(?P<niche>\S+))?(?: (?P<scores>.*?))? (?P<age>\d+)d(?P<stale> stale)?"
                   r": (?P<summary>.*?)(?: \[(?P<extras>[^\[\]]*)\])?" + _PROV + "$")
# a pack line: '#12 brand-voice @gtm: text +why [user 2026-10-03 via cli]',
# 'global#3 preference: text [import 2026-09-01]'
_PACK_LINE = re.compile(r"^(?P<item>(?:[\w-]+)?#\d+) (?P<type>\S+)(?: @(?P<niche>\S+))?: "
                        r"(?P<text>.*?)(?: (?P<marker>\+why|\+body))?" + _PROV + "$")
_SCORE_KEYS = {"i": "impact", "e": "effort", "c": "confidence"}


class Unsupported(Exception):
    """The build has no agent-reachable way to do this."""

    def __init__(self, capability: str) -> None:
        super().__init__(f"not supported by this build: {capability}")
        self.capability = capability


class ToolError(Exception):
    """The tool answered with an error (isError): what the agent is told went wrong."""


# --------------------------------------------------------------------------- transport

_client = None


def _mcp():
    """One MCP connection per process (a spawned scenario worker opens its own)."""
    global _client
    if _client is None:
        from starlette.testclient import TestClient

        from mayinsa.interfaces.http_api import create_app
        _client = TestClient(create_app())
        _client.__enter__()  # runs the lifespan: the MCP session manager
        atexit.register(_client.__exit__, None, None, None)
    return _client


def call(tool: str, **arguments: Any) -> str:
    """A tools/call; the text the model reads. A tool error raises ``ToolError``."""
    r = _mcp().post("/mcp", headers={"Accept": "application/json, text/event-stream",
                                      "Content-Type": "application/json",
                                      "User-Agent": "scenario-agent/1.0"},
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": tool, "arguments": arguments}})
    r.raise_for_status()
    result = r.json()["result"]
    text = "\n".join(b["text"] for b in result["content"])
    if result["isError"]:
        raise ToolError(text)
    return text


def call_json(tool: str, **arguments: Any) -> Any:
    """A deprecated alias: its old JSON answer (one block per list element)."""
    blocks = call(tool, **arguments)
    return json.loads(blocks)


# --------------------------------------------------------------------------- shapes


@dataclass
class SaveResult:
    status: str  # stored | deduped | updated | rejected
    item: str | None = None
    reason: str | None = None
    similar: list[str] = field(default_factory=list)
    note: str | None = None
    version_id: str | None = None


@dataclass
class Item:
    item: str
    type: str
    summary: str
    body: str | None = None
    status: str | None = None
    fields: dict[str, Any] = field(default_factory=dict)
    niche: str | None = None
    stale: bool = False
    extras: str | None = None
    origin: str | None = None  # what the line's provenance tag says
    client: str | None = None


@dataclass
class Page:
    items: list[Item]
    total: int | None
    next_cursor: str | None
    rendered: str  # exactly what the agent read

    @property
    def tokens(self) -> int:
        return estimate_tokens(self.rendered)


@dataclass
class Ranked:
    ranked: list[Item]
    unscored: list[Item]


@dataclass
class PackRule:
    item: str
    type: str
    text: str
    niche: str | None = None
    why: bool = False  # the line says a reason is stored (+why)
    origin: str | None = None
    client: str | None = None


@dataclass
class Catalog:
    hints: list[str]


@dataclass
class Pack:
    pinned: list[PackRule]
    catalog: Catalog
    rendered: str


def _scores(text: str | None) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for token in (text or "").split():
        if token[:1] in _SCORE_KEYS and token[1:].isdigit():
            fields[_SCORE_KEYS[token[0]]] = int(token[1:])
        elif "=" in token:
            k, v = token.split("=", 1)
            fields[k] = int(v) if v.isdigit() else v
    return fields


def parse_line(line: str) -> Item:
    m = _LINE.match(line)
    if not m:
        raise AssertionError(f"not an item line: {line!r}")
    status = m["status"]
    return Item(item=m["item"], type=m["type"],
                status=None if status == "old-version" else status,
                niche=m["niche"], fields=_scores(m["scores"]), stale=bool(m["stale"]),
                summary=m["summary"], extras=m["extras"], origin=m["origin"], client=m["client"])


def _item_lines(text: str) -> list[Item]:
    return [parse_line(line) for line in text.splitlines() if re.match(r"^(?:[\w-]+)?#\d+ ", line)]


def parse_write(text: str) -> SaveResult:
    if text.startswith("rejected: "):
        return SaveResult(status="rejected", reason=text[len("rejected: "):])
    head = re.match(r"^(stored|deduped|updated) (\S+)(?: \(version id ([0-9a-f-]{36})\))?", text)
    if not head:
        raise AssertionError(f"not a write result: {text!r}")
    note = next((ln[len("note: "):] for ln in text.splitlines() if ln.startswith("note: ")), None)
    similar = re.findall(r"^  ((?:[\w-]+)?#\d+) \(\d\.\d\d\): ", text, flags=re.M)
    return SaveResult(status=head[1], item=head[2], version_id=head[3], similar=similar,
                      note=note)


def parse_pack(text: str) -> Pack:
    assert text.startswith("Memory pack: "), text[:80]
    blocks = text.split("\n\n")
    sections = {s.split("\n", 1)[0]: s.split("\n")[1:] for s in blocks}
    rules = next((lines for head, lines in sections.items() if head.startswith("Rules in force")),
                 [])
    shown = re.search(r"^Rules in force \((\d+) shown", text, flags=re.M)
    # rules always come right after the title: a renamed header must fail, not read as "none"
    if len(blocks) > 1 and not shown:
        assert not any(_PACK_LINE.match(ln) for ln in blocks[1].split("\n")[1:]), blocks[1][:200]
    pinned = []
    for line in rules:
        m = _PACK_LINE.match(line)
        assert m, f"not a pack line: {line!r}"
        pinned.append(PackRule(item=m["item"], type=m["type"], text=m["text"], niche=m["niche"],
                               why=m["marker"] == "+why", origin=m["origin"],
                               client=m["client"]))
    assert len(pinned) == (int(shown[1]) if shown else 0), (shown and shown[0], len(pinned))
    hints = [ln[2:] for ln in sections.get("Notes:", [])]
    return Pack(pinned=pinned, catalog=Catalog(hints=hints), rendered=text)


def parse_get(text: str) -> Item:
    lines = text.split("\n")
    head = re.match(r"^((?:[\w-]+)?#\d+) (\S+) \((\w+)\)(?: (" + _STATUSES + r"))?(?: @(\S+))? in ",
                    lines[0])
    if not head:
        raise LookupError(text)
    summary = next(ln[len("Summary: "):] for ln in lines if ln.startswith("Summary: "))
    fields = next((_scores(ln[len("Fields: "):]) for ln in lines if ln.startswith("Fields: ")), {})
    body = text.split("\nBody:\n", 1)[1] if "\nBody:\n" in text else None
    return Item(item=head[1], type=head[2], status=head[4], niche=head[5], summary=summary,
                body=body, fields=fields)


# --------------------------------------------------------------------------- memory


class Memory:
    """One throwaway project, driven only through the MCP tools."""

    def __init__(self, project: str) -> None:
        self.project = project

    # ------------------------------------------------------------------ setup
    @classmethod
    def create(cls) -> "Memory":
        slug = f"scn-{uuid.uuid4().hex[:10]}"
        service.create_project(slug, title="scenario")
        for name, policy in TYPES.items():
            service.create_type(slug, name, **policy)
        return cls(slug)

    def drop(self) -> None:
        with tx() as cur:
            cur.execute("DELETE FROM fg_projects WHERE slug = %s", (self.project,))

    def create_niche(self, path: str) -> None:
        service.create_niche(self.project, path)

    # ------------------------------------------------------------------ writes
    def save(self, type: str, summary: str, *, body: str | None = None,
             niche: str | None = None, fields: dict[str, Any] | None = None,
             status: str | None = None, supersedes: str | None = None,
             origin: str | None = None, subject: str | None = None) -> SaveResult:
        args = dict(project=self.project, type=type, content=summary, body=body, niche=niche,
                    fields=fields, status=status, supersedes=supersedes, origin=origin,
                    subject=subject)
        return parse_write(call("remember", **{k: v for k, v in args.items() if v is not None}))

    def save_many(self, entries: list[dict[str, Any]]) -> list[SaveResult]:
        text = call("remember", project=self.project, entries=entries)
        results = re.split(r"\n(?=\d+\. )", text)[1:]  # after the counts line
        return [parse_write(re.sub(r"^\d+\. ", "", r).replace("\n   ", "\n")) for r in results]

    def update(self, item: str, *, summary: str | None = None,
               fields: dict[str, Any] | None = None, status: str | None = None,
               merged_into: str | None = None) -> SaveResult:
        args = dict(item=item, project=self.project, content=summary, fields=fields,
                    status=status, merged_into=merged_into)
        return parse_write(call("update", **{k: v for k, v in args.items() if v is not None}))

    def forget(self, item: str, *, hard: bool = False) -> str:
        return call("forget", item=item, project=self.project, hard=hard)

    # ------------------------------------------------------------------ reads
    def get(self, item: str) -> Item:
        return parse_get(call("get", items=[item], project=self.project))

    def list(self, *, type: str | None = None, status: str | None = None,
             niche: str | None = None, token_budget: int | None = None,
             cursor: str | None = None, sort: str | None = None) -> Page:
        args = dict(project=self.project, type=type, status=status, niche=niche,
                    budget=token_budget, cursor=cursor, sort=sort)
        text = call("list", **{k: v for k, v in args.items() if v is not None})
        head = re.match(r"^Items in \S+: (\d+) in all, (\d+) on this page"
                        r'(?:, next page: pass cursor="([^"]+)")?', text)
        assert head, text
        items = _item_lines(text)
        assert len(items) == int(head[2]), (head[0], len(items))  # every line parsed
        return Page(items=items, total=int(head[1]), next_cursor=head[3], rendered=text)

    def list_all(self, **filters: Any) -> tuple[list[Item], list[Page]]:
        """Follow cursors to the end, as an agent asked for 'everything' would."""
        pages = [self.list(**filters)]
        while pages[-1].next_cursor:
            pages.append(self.list(**filters, cursor=pages[-1].next_cursor))
        return [i for p in pages for i in p.items], pages

    def rank(self, *, type: str, by: str = "roi") -> Ranked:
        items, pages = self.list_all(type=type, sort=by)
        scored = int(re.search(r": (\d+) scored, then \d+ unscored", pages[0].rendered)[1])
        return Ranked(ranked=items[:scored], unscored=items[scored:])

    def search(self, query: str, *, include_superseded: bool = False) -> list[Item]:
        text = call("search_memory", project=self.project, query=query, limit=_SEARCH_MAX,
                    include_superseded=include_superseded)
        count = re.match(r'^Search ".*" in \S+: (\d+) match\(es\)', text)
        assert count, text[:120]
        items = _item_lines(text)
        assert len(items) == int(count[1]), (count[0], len(items))  # an empty parse isn't "none"
        return items

    def context(self, *, niche: str | None = None, hint: str | None = None) -> Pack:
        args = dict(project=self.project, niche=niche, hint=hint)
        return parse_pack(call("context", **{k: v for k, v in args.items() if v is not None}))
