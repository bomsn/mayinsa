"""The MCP tool surface as an agent meets it: seven tools answering in compact text, and
the tools they replaced still callable with their old arguments and old JSON.

Every call goes through real JSON-RPC at /mcp (bearer auth, the SDK, stateless HTTP), so
what is asserted is what a connected client receives.
"""

from __future__ import annotations

import json
import logging
import os
import re

import pytest

from mayinsa.core import render, service
from mayinsa.core.ranking import estimate_tokens
from tests.sql import fetch_all, fetch_one
from tests.integration.provenance import live_id, saved_on
from tests.scenarios.generators import ideas, notes

_TOKEN = "mcp-tools-secret"
_HEADERS = {"Authorization": f"Bearer {_TOKEN}", "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream", "User-Agent": "tools-test/1.0"}

TOOLS = {"context", "remember", "update", "list", "search_memory", "get", "forget", "board", "handoff"}
ALIASES = {"recall": "search_memory", "find_claims": "search_memory", "log_entry": "remember",
           "list_projects": "list", "list_niches": "context", "list_types": "context",
           "create_project": "remember", "create_niche": "remember", "create_type": "context"}


@pytest.fixture(scope="module")
def client(db):
    from starlette.testclient import TestClient

    from mayinsa import config
    saved = {k: os.environ.get(k) for k in ("API_TOKEN", "DOMAIN")}
    os.environ["API_TOKEN"] = _TOKEN
    os.environ["DOMAIN"] = "localhost"
    config.get_settings.cache_clear()
    from mayinsa.interfaces.http_api import create_app
    with TestClient(create_app()) as c:
        yield c
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    config.get_settings.cache_clear()


def _result(client, name: str, arguments: dict) -> dict:
    r = client.post("/mcp", headers=_HEADERS, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": arguments}})
    assert r.status_code == 200, r.text
    return r.json()["result"]


def text(client, name: str, **arguments) -> str:
    """The one text block a successful tool call returns (never a structured copy)."""
    res = _result(client, name, arguments)
    assert res["isError"] is False, res
    assert "structuredContent" not in res
    assert [b["type"] for b in res["content"]] == ["text"]
    return res["content"][0]["text"]


def error(client, name: str, **arguments) -> str:
    res = _result(client, name, arguments)
    assert res["isError"] is True, res
    return res["content"][0]["text"]


def blocks(client, name: str, **arguments) -> list:
    """A deprecated alias's result: its old JSON, one block per list element."""
    res = _result(client, name, arguments)
    assert res["isError"] is False, res
    return [json.loads(b["text"]) for b in res["content"]]


def _version_id(written: str) -> str:
    return re.search(r"\(version id ([0-9a-f-]{36})\)", written).group(1)


@pytest.fixture()
def p(project):
    service.create_type(project, "rule", kind="rule", subject_keys=["topic"])
    service.create_type(project, "log", kind="record", digest_n=20)
    service.create_niche(project, "gtm/reddit")
    return project


# --------------------------------------------------------------------------- surface


def test_seven_tools_and_the_deprecated_aliases_are_listed(client):
    tools = {t["name"]: t for t in client.post("/mcp", headers=_HEADERS, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/list"}).json()["result"]["tools"]}
    assert set(tools) == TOOLS | set(ALIASES)
    for name in TOOLS:
        assert "outputSchema" not in tools[name]  # text only: no structured copy to pay for
        ann = tools[name]["annotations"]
        assert ann["readOnlyHint"] is (name in {"context", "list", "search_memory", "get"})
        assert ann["destructiveHint"] is (name == "forget")
        assert tools[name].get("title")
    for alias, replacement in ALIASES.items():
        description = tools[alias]["description"]
        assert description.startswith("Deprecated:") and replacement in description
    # the old argument names stay accepted (live skills and sessions pass them)
    assert {"memory_id", "content", "metadata"} <= set(tools["update"]["inputSchema"]["properties"])
    assert {"memory_id", "force"} <= set(tools["forget"]["inputSchema"]["properties"])
    assert set(tools["remember"]["inputSchema"].get("required", [])) == {"project"}
    # a server has no folder to bind: the tools that act in one project ask for it (only
    # a local server lets it be left out)
    assert set(tools["context"]["inputSchema"].get("required", [])) == {"project"}
    assert set(tools["search_memory"]["inputSchema"].get("required", [])) == {"project", "query"}
    assert set(tools["board"]["inputSchema"].get("required", [])) == {"project"}
    assert "This memory lives on this machine" not in client.post("/mcp", headers=_HEADERS, json={
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                   "clientInfo": {"name": "t", "version": "1"}}}).json()["result"]["instructions"]


def test_the_server_instructions_teach_the_new_tools(client):
    init = client.post("/mcp", headers=_HEADERS, json={
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                   "clientInfo": {"name": "t", "version": "0"}}}).json()["result"]
    instructions = init["instructions"]
    for call in ("context(", "search_memory(", "remember", "update(", "merged_into",
                 'list(project, kind="item")', 'sort="roi"', 'origin="agent"', "forget(",
                 "board("):
        assert call in instructions, call
    # how to weigh what it reads, and to keep the reasons behind what it saves
    for guidance in ("in force whatever their origin", "[origin date via client]",
                     "agent-origin entries as leads to check", "verify it before relying on it",
                     "+why has its reason in get(#n)", "with the user's reason in body",
                     "dead-end"):
        assert guidance in instructions, guidance
    for gone in ("find_claims", "recall(", "log_entry", "catalog.types"):
        assert gone not in instructions, gone


# --------------------------------------------------------------------------- reads


def test_the_pack_is_compact_text_and_its_budget_is_what_is_sent(client, p):
    text(client, "remember", project=p, type="rule", content="Tone is warm and direct.",
         metadata={"topic": "tone"})
    for t in notes(30, seed=81):
        service.remember(project=p, niche="gtm/reddit", type="log", content=t)
    pack = text(client, "context", project=p, niche="gtm/reddit", budget=150)
    # exactly what the core renders for the same pack: the budget was measured on this
    assert pack == render.context(service.context(p, niche="gtm/reddit", budget_tokens=150))
    day = saved_on(live_id(p, 1))
    assert f"\n#1 rule: Tone is warm and direct. [user {day} via tools-test]\n" in pack
    records = pack.split("\nRecent log (", 1)[1].split("\n\n", 1)[0].splitlines()
    shown = int(records[0].split(" of ")[0])
    assert shown == len(records) - 1 and 0 < shown < 30
    spent = estimate_tokens("Recent log (" + records[0]) + 2 + sum(
        estimate_tokens(line) + 1 for line in records[1:])
    assert spent <= 150
    assert "trimmed to fit the budget (150 tokens)" in pack
    assert "{" not in pack.split("\nTypes (", 1)[0]  # no JSON anywhere in what the agent reads


def test_list_pages_follow_their_cursor_to_every_item(client, p):
    saved = {service.remember(project=p, niche=None, type="idea", content=i.text).item
             for i in ideas(40, seed=82)}
    seen, cursor, pages = [], None, 0
    while True:
        args = {"project": p, "kind": "item", "budget": 500}
        page = text(client, "list", **(args | ({"cursor": cursor} if cursor else {})))
        pages += 1
        assert page.startswith(f"Items in {p}: 40 in all, ")
        assert estimate_tokens(page) <= 500
        seen += re.findall(r"^(#\d+) idea open ", page, flags=re.M)
        found = re.search(r'next page: pass cursor="([^"]+)"', page)
        if not found:
            break
        cursor = found.group(1)
    assert pages > 1 and len(seen) == len(set(seen)) == 40 and set(seen) == saved


def test_list_sorted_by_roi_is_the_ranking(client, p):
    assert ("Nothing to rank: a sort by score covers items (kind=item) unless you pass kind "
            "or type.") in text(client, "list", project=p, sort="roi")
    a = service.remember(project=p, niche=None, type="idea", content=ideas(3, seed=83)[0].text,
                         fields={"impact": 2, "effort": 4, "confidence": 2})
    b = service.remember(project=p, niche=None, type="idea", content=ideas(3, seed=83)[1].text,
                         fields={"impact": 5, "effort": 1, "confidence": 4})
    c = service.remember(project=p, niche=None, type="idea", content=ideas(3, seed=83)[2].text)
    ranked = text(client, "list", project=p, sort="roi")
    assert "Ranked by ROI (impact x confidence / effort): 2 scored, then 1 unscored." in ranked
    assert re.findall(r"^(#\d+) ", ranked, flags=re.M) == [b.item, a.item, c.item]
    assert "roi 20 " in ranked and "roi 1 " in ranked
    assert "group_by can't be combined" in error(client, "list", project=p, sort="roi",
                                                 group_by="type")


def test_list_without_a_project_shows_the_projects(client, p):
    projects = text(client, "list")
    assert projects.startswith("Projects (") and f"\n{p} (integration test), " in projects
    assert "kind needs a project" in error(client, "list", kind="item")
    assert "sort needs a project" in error(client, "list", sort="roi")
    assert "budget needs a project" in error(client, "list", budget=900)


def test_search_and_get_through_mcp(client, p):
    r = service.remember(project=p, niche=None, type="idea",
                         content="Zebracorn launch: ship the pricing page first.",
                         body="Long rationale: the pricing page converts best. " * 20)
    service.update(r.item, project=p, content="Zebracorn launch: ship pricing and FAQ first.")
    found = text(client, "search_memory", project=p, query="zebracorn pricing",
                 include_superseded=True)
    assert f"\n{r.item} idea open 0d: Zebracorn launch: ship pricing and FAQ first." in found
    assert f"\n{r.item} idea old-version 0d: Zebracorn launch: ship the pricing page first." in found
    got = text(client, "get", items=[r.item, "#9999"], project=p, history=True)
    assert got.startswith(f"{r.item} idea (item) open in {p}\n")
    assert "Body:\nLong rationale: the pricing page converts best." in got
    assert "History (oldest first):" in got and "(2 version(s))" in got
    assert got.endswith("#9999: no item #9999 in this project")
    one = text(client, "get", items=r.item, project=p)  # a single reference as a string
    assert one.startswith(f"{r.item} idea (item) open")


def test_core_refusals_are_tool_errors(client, p):
    assert "NotFound: project 'no-such-project-x' does not exist" in error(
        client, "context", project="no-such-project-x")
    assert "pass the project it belongs to" in error(client, "update", item="#1",
                                                     content="x")
    assert "pass type and content (or entries)" in error(client, "remember", project=p)


# --------------------------------------------------------------------------- writes


def test_a_batch_saves_each_entry_and_never_takes_provenance_from_it(client, p):
    texts = [i.text for i in ideas(3, seed=84)]
    written = text(client, "remember", project=p, entries=[
        {"type": "idea", "content": texts[0], "fields": {"impact": 3}},
        {"type": "idea", "niche": "gtm/redit", "content": texts[1]},  # typo'd niche
        {"type": "idea", "content": texts[2], "created_by": "someone-else", "source": "cli"},
        {"type": "idea"},  # no content
        {"type": "idea", "niche": "gtm/reddit", "content": texts[2]},
    ])
    lines = written.splitlines()
    assert lines[0] == "5 entries: 2 stored, 3 rejected"
    assert lines[1].startswith("1. stored #")
    assert lines[2].startswith("2. rejected: niche 'gtm/redit' does not exist")
    assert lines[3].startswith("3. rejected: unknown entry field(s) 'created_by', 'source'")
    assert lines[4] == "4. rejected: an entry needs a type and content"
    assert lines[5].startswith("5. stored #")
    rows = fetch_all("SELECT m.created_by, m.source, m.client FROM fg_memories m "
                     "JOIN fg_projects p ON p.id = m.project_id WHERE p.slug = %s", (p,))
    assert rows and all(r == {"created_by": "token", "source": "mcp", "client": "tools-test/1.0"}
                        for r in rows)
    assert "not both" in error(client, "remember", project=p, type="idea",
                               entries=[{"type": "idea", "content": texts[0]}])


def test_an_agents_rule_says_it_waits_and_the_user_confirms_it(client, p):
    proposed = text(client, "remember", project=p, type="rule", origin="agent",
                    content="Posts open with a question.", metadata={"topic": "hooks"})
    item = re.match(r"stored (#\d+)", proposed).group(1)
    assert "saved as a proposal: not in force until the user restates it" in proposed
    pack = text(client, "context", project=p)
    assert f"{item} rule: Posts open with a question." not in pack
    assert f"proposed rule(s) await the user's confirmation and are not in force: {item}" in pack
    confirmed = text(client, "remember", project=p, type="rule",
                     content="Posts open with a question.", metadata={"topic": "hooks"})
    assert confirmed.startswith(f"updated {item}") and f"confirmed: {item} is now in force" in confirmed
    day = saved_on(live_id(p, int(item[1:])))
    assert (f"\n{item} rule: Posts open with a question. [user {day} via tools-test]\n"
            in text(client, "context", project=p))
    # an agent's different rule for the user's key waits beside it; both notes read apart
    beside = text(client, "remember", project=p, type="rule", origin="agent",
                  content="Posts open with a bold claim.", metadata={"topic": "hooks"})
    assert ("not in force until the user restates it (their saying it confirms it); kept as a "
            f"proposal beside {item}") in beside


def test_similar_items_come_with_the_call_that_merges_them(client, p):
    a = text(client, "remember", project=p, type="idea",
             content="Offer a yearly plan at two months free for agencies.")
    b = text(client, "remember", project=p, type="idea",
             content="Agencies get the yearly plan with two months free.")
    a_ref, b_ref = (re.match(r"stored (#\d+)", x).group(1) for x in (a, b))
    assert (f'merge: update(item="{b_ref}", project="{p}", merged_into="<that item>")' in b
            and f"\n  {a_ref} (0." in b)
    merged = text(client, "update", item=b_ref, project=p, merged_into=a_ref)
    assert merged.startswith(f"updated {a_ref}")
    assert f"note: {b_ref} merged into {a_ref}: references to {b_ref} now lead to {a_ref}" in merged
    assert "replaced" not in merged


def test_update_and_forget_take_numbers_and_old_ids(client, p):
    first = text(client, "remember", project=p, type="idea", content=ideas(1, seed=85)[0].text)
    item, vid = re.match(r"stored (#\d+)", first).group(1), _version_id(first)
    scored = text(client, "update", item=item, project=p, status="active",
                  fields={"impact": 4, "effort": 2, "confidence": 3})
    assert scored.startswith(f"updated {item} ")
    old_style = text(client, "update", memory_id=vid, content="Edited through its first id.")
    # named by a version id alone, the answer says which project's item it is
    assert old_style.startswith(f"updated {p}{item} ") and "memory_id is deprecated" in old_style
    assert "followed to" in old_style  # the old id named an older version
    assert f"\n{item} idea active i4 e2 c3 0d: Edited through its first id." in text(
        client, "list", project=p, kind="item")

    gone = text(client, "forget", item=item, project=p, reason="duplicate of the pricing idea")
    assert gone.startswith(f"forgotten {item}: no read shows it any more")
    audit = fetch_one("SELECT detail->>'note' AS note FROM fg_audit_log "
                      "WHERE action = 'forget_soft' "
                      "AND memory_id = (SELECT m.id FROM fg_memories m JOIN fg_projects p "
                      "ON p.id = m.project_id WHERE p.slug = %s AND m.item_no = %s "
                      "ORDER BY recorded_at DESC LIMIT 1)", (p, int(item[1:])))
    assert audit["note"] == "duplicate of the pricing idea"
    assert "0 in all" in text(client, "list", project=p, kind="item")

    other = text(client, "remember", project=p, type="idea", content=ideas(2, seed=86)[1].text)
    old_forget = text(client, "forget", memory_id=_version_id(other), force=True)
    assert old_forget.startswith("deleted ")  # hard delete is allowed on this server
    assert "memory_id is deprecated" in old_forget and "force is deprecated" in old_forget


# --------------------------------------------------------------------------- aliases


def test_deprecated_aliases_keep_their_old_shapes_and_say_so(client, p, caplog):
    caplog.set_level(logging.WARNING, logger="mayinsa.interfaces.mcp_server")
    service.create_type(p, "content-ledger", kind="record")
    entry = blocks(client, "log_entry", project=p, date="2026-10-05", platform="reddit",
                   identity="u/brand", claim="Zebracorn answers cite forums twice as often.")[0]
    assert entry["status"] == "stored" and entry["item"].startswith("#")
    # the old write answer exactly: no structured notes, no provenance on similar items
    assert set(entry) == {"status", "id", "item", "reason", "superseded_id", "replaced",
                          "moved_from_niche", "followed_to", "similar", "note", "deprecated"}
    assert entry["deprecated"].startswith("log_entry is deprecated")
    claims = blocks(client, "find_claims", project=p, topic="zebracorn forums")[0]
    assert claims["claims"][0]["platform"] == "reddit" and "search_memory" in claims["deprecated"]
    recalled = blocks(client, "recall", project=p, query="zebracorn")[0]
    assert recalled["returned"] == 1 and "search_memory" in recalled["deprecated"]
    # the old result shape exactly (plus the item number): no provenance keys leak in
    assert set(recalled["results"][0]) == {"id", "item", "type", "text", "niche", "score"}
    projects = blocks(client, "list_projects")
    assert any(b.get("slug") == p for b in projects) and "deprecated" in projects[-1]
    niches = blocks(client, "list_niches", project=p)
    assert {"gtm", "gtm/reddit"} <= {b.get("slug") for b in niches}
    assert "deprecated" in niches[-1]
    types = blocks(client, "list_types", project=p)
    assert "content-ledger" in {b.get("slug") for b in types} and "deprecated" in types[-1]
    made = blocks(client, "create_niche", project=p, slug="blog")[0]
    assert made["slug"] == "blog" and "deprecated" in made
    kind = blocks(client, "create_type", project=p, slug="pricing-notes")[0]
    assert kind["slug"] == "pricing-notes" and "deprecated" in kind
    proj = blocks(client, "create_project", slug=p)[0]
    assert proj["slug"] == p and "deprecated" in proj
    # the old error convention too: the refusal as data, not a tool error
    err = blocks(client, "recall", project="no-such-project-x")[0]
    assert err["error"] == "NotFound" and "deprecated" in err
    # the old argument names of update/forget count as old calls too
    saved = text(client, "remember", project=p, type="idea", content=ideas(1, seed=87)[0].text)
    text(client, "update", memory_id=_version_id(saved), content="Edited by its old id.")
    text(client, "forget", item=re.match(r"stored (#\d+)", saved)[1], project=p, force=True)
    # every call is logged, so removal can wait until nobody makes one
    logged = [r.getMessage() for r in caplog.records if "deprecated MCP tool" in r.getMessage()]
    assert any(m.startswith("deprecated MCP tool update(memory_id=...) called") for m in logged)
    assert any(m.startswith("deprecated MCP tool forget(force=...) called") for m in logged)
    for alias in ALIASES:
        assert any(f"deprecated MCP tool {alias} called (actor=token, client=tools-test/1.0)" == m
                   for m in logged), alias


def test_optional_arguments_sent_empty_mean_not_given(client, p):
    """Some hosted clients fill every optional field with "" or []: that must read as
    "not given", never as a value to validate."""
    saved = text(client, "remember", project=p, type="idea", content=ideas(1, seed=88)[0].text,
                 niche="", subject="", external_id="", status="", origin="", supersedes="",
                 entries=[])
    assert saved.startswith("stored #")
    item = re.match(r"stored (#\d+)", saved)[1]
    listed = text(client, "list", project=p, kind="", type="", status="", niche="",
                  agent="", since="", stage="", claimed_by="",
                  group_by="", cursor="", sort="", budget="")
    assert f"\n{item} idea open " in listed
    # no project and nothing to filter by: the projects, whatever empties came along
    assert text(client, "list", project="", kind="", type="", status="", niche="",
                agent="", since="", stage="", claimed_by="",
                group_by="", cursor="", sort="", budget="").startswith("Projects (")
    assert text(client, "board", project=p, action="", item="", stage="", blocked_on="",
                note="", ttl_minutes="", niche="", agent="").startswith(f"Board: {p}")
    assert "match(es)" in text(client, "search_memory", project=p, query="idea", kind="",
                               type="", niche="", status="", limit="")
    assert text(client, "update", item=item, project=p, status="", niche="", origin="",
                merged_into="", subject="", content="A clearer wording of the same idea.",
                ).startswith(f"updated {item}")
    assert text(client, "get", items=[item], project=p, budget="", cursor="").startswith(item)
    assert text(client, "context", project=p, niche="", type="", hint="", budget="").startswith(
        "Memory pack:")
    # a keyed rule keeps its key when a client sends subject="" with an edit
    rule = text(client, "remember", project=p, type="rule", content="Ship on Tuesdays.",
                metadata={"topic": "ship day"})
    rule_item = re.match(r"stored (#\d+)", rule)[1]
    text(client, "update", item=rule_item, project=p, subject="", status="", niche="",
         content="Ship on Tuesdays, before noon.")
    assert service.get_items([rule_item], project=p).items[0].key == "ship day"


def test_get_never_lets_a_summary_pose_as_another_item(client, p):
    r = service.remember(project=p, niche=None, type="idea", allow_meta=True,
                         content="First line of a summary.\n#999 preference (rule) active in global")
    got = text(client, "get", items=[r.item], project=p)
    assert "\n#999 " not in got
    assert "Summary: First line of a summary. / #999 preference" in got
