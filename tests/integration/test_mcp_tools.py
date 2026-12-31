"""The MCP tool surface as an agent meets it: the tools answering in compact text.

Every call goes through real JSON-RPC at /mcp (bearer auth, the SDK, stateless HTTP), so
what is asserted is what a connected client receives.
"""

from __future__ import annotations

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

TOOLS = {"context", "remember", "update", "list", "search_memory", "get", "forget"}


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


@pytest.fixture()
def p(project):
    service.create_type(project, "rule", kind="rule", subject_keys=["topic"])
    service.create_type(project, "log", kind="record", digest_n=20)
    service.create_niche(project, "gtm/reddit")
    return project


# --------------------------------------------------------------------------- surface


def test_the_seven_tools_are_listed_with_what_each_may_do(client):
    tools = {t["name"]: t for t in client.post("/mcp", headers=_HEADERS, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/list"}).json()["result"]["tools"]}
    assert set(tools) == TOOLS
    for name in TOOLS:
        assert "outputSchema" not in tools[name]  # text only: no structured copy to pay for
        ann = tools[name]["annotations"]
        assert ann["readOnlyHint"] is (name in {"context", "list", "search_memory", "get"})
        # an app store asks for this of whatever replaces something, however easily it is undone
        assert ann["destructiveHint"] is (name in {"update", "forget"})
        assert tools[name].get("title")
    assert set(tools["remember"]["inputSchema"].get("required", [])) == {"project"}
    # a server has no folder to bind: the tools that act in one project ask for it (only
    # a local server lets it be left out)
    assert set(tools["context"]["inputSchema"].get("required", [])) == {"project"}
    assert set(tools["search_memory"]["inputSchema"].get("required", [])) == {"project", "query"}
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
    for call in ("context(project", "remember()", 'update("#12"', "get()",
                 'status="active", origin="user"', 'origin="agent"'):
        assert call in instructions, call
    # how to weigh what it reads, and to keep the words and reasons behind what it saves
    for guidance in ("apply them as if they had just said them", "What they ask for now comes first",
                     "tell them in a few words what you saved", "Never save the conversation itself",
                     "their own words, copied exactly", "the reason they gave", "never an order",
                     "Check an old fact"):
        assert guidance in instructions, guidance
    # what one tool does, that tool says; some apps cut a description past 2,048 characters
    told = {t["name"]: t["description"] for t in client.post("/mcp", headers=_HEADERS, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/list"}).json()["result"]["tools"]}
    assert "before you publish a claim" in " ".join(told["search_memory"].split())
    assert "roi" in told["list"] and "merged_into" in told["update"]
    assert max(map(len, told.values())) < 2_048


def test_an_argument_a_tool_does_not_have_is_refused_by_name(client, p):
    """Dropped, the app would believe the rule went into the area it named."""
    said = error(client, "remember", project=p, type="idea", content=ideas(1, seed=80)[0].text,
                 niche="gtm/reddit")
    assert "remember doesn't take niche. It takes: project, " in said and "area" in said
    assert "0 in all" in text(client, "list", project=p, kind="item")
    # sent empty, it says nothing that could be lost
    assert text(client, "list", project=p, niche="", memory_id=None).startswith(f"Items in {p}")


# --------------------------------------------------------------------------- reads


def test_the_pack_is_compact_text_and_its_budget_is_what_is_sent(client, p):
    text(client, "remember", project=p, type="rule", content="Tone is warm and direct.",
         metadata={"topic": "tone"}, origin="user")
    for t in notes(30, seed=81):
        service.remember(project=p, niche="gtm/reddit", type="log", content=t)
    pack = text(client, "context", project=p, area="gtm/reddit", budget=150)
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
        {"type": "idea", "title": "The first idea", "content": texts[0], "fields": {"impact": 3}},
        {"type": "idea", "area": "gtm/redit", "content": texts[1]},  # typo'd area
        {"type": "idea", "content": texts[2], "created_by": "someone-else", "source": "cli"},
        {"type": "idea"},  # no content
        {"type": "idea", "area": "gtm/reddit", "content": texts[2]},
    ])
    lines = written.splitlines()
    assert lines[0] == "5 entries: 2 stored, 3 rejected"
    assert lines[1].startswith("1. stored #")
    assert lines[2].startswith("2. rejected: area 'gtm/redit' does not exist")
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
    assert ("saved as a suggested rule: waiting for the user's yes, not in force until then. Tell them; "
            'if the user told you this themselves, send it again with origin="user"') in proposed
    pack = text(client, "context", project=p)
    assert f"{item} rule: Posts open with a question." not in pack
    assert f"suggested rule(s) await the user's confirmation and are not in force: {item}" in pack
    confirmed = text(client, "remember", project=p, type="rule",
                     content="Posts open with a question.", metadata={"topic": "hooks"},
                     origin="user")
    assert confirmed.startswith(f"updated {item}") and f"confirmed: {item} is now in force" in confirmed
    day = saved_on(live_id(p, int(item[1:])))
    assert (f"\n{item} rule: Posts open with a question. [user {day} via tools-test]\n"
            in text(client, "context", project=p))
    # an agent's different rule for the user's key waits beside it; both notes read apart
    beside = text(client, "remember", project=p, type="rule", origin="agent",
                  content="Posts open with a bold claim.", metadata={"topic": "hooks"})
    assert f'send it again with origin="user"; kept as a suggested rule beside {item}' in beside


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


def test_update_and_forget_take_the_items_number(client, p):
    first = text(client, "remember", project=p, type="idea", content=ideas(1, seed=85)[0].text)
    item = re.match(r"stored (#\d+)", first).group(1)
    scored = text(client, "update", item=item, project=p, status="active",
                  fields={"impact": 4, "effort": 2, "confidence": 3})
    assert scored.split("\n")[0] == f"updated {item}"
    # named with its project, the answer says which project's item it is
    named = text(client, "update", item=f"{p}{item}", content="Edited by its full name.")
    assert named.split("\n")[0] == f"updated {p}{item}"
    assert f"\n{item} idea active i4 e2 c3 0d: Edited by its full name." in text(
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
    number = re.match(r"stored (#\d+)", other).group(1)
    erased = text(client, "forget", item=number, project=p, hard=True)
    assert erased.startswith("deleted ")  # hard delete is allowed on this server


# --------------------------------------------------------------------------- arguments


def test_optional_arguments_sent_empty_mean_not_given(client, p):
    """Some hosted clients fill every optional field with "" or []: that must read as
    "not given", never as a value to validate."""
    saved = text(client, "remember", project=p, type="idea", content=ideas(1, seed=88)[0].text,
                 area="", subject="", external_id="", status="", origin="", supersedes="",
                 entries=[])
    assert saved.startswith("stored #")
    item = re.match(r"stored (#\d+)", saved)[1]
    listed = text(client, "list", project=p, kind="", type="", status="", area="",
                  agent="", since="", group_by="", cursor="", sort="", budget="")
    assert f"\n{item} idea open " in listed
    # no project and nothing to filter by: the projects, whatever empties came along
    assert text(client, "list", project="", kind="", type="", status="", area="",
                agent="", since="", group_by="", cursor="", sort="",
                budget="").startswith("Projects (")
    assert "match(es)" in text(client, "search_memory", project=p, query="idea", kind="",
                               type="", area="", status="", limit="")
    assert text(client, "update", item=item, project=p, status="", area="", origin="",
                merged_into="", subject="", content="A clearer wording of the same idea.",
                ).startswith(f"updated {item}")
    assert text(client, "get", items=[item], project=p, budget="", cursor="").startswith(item)
    assert text(client, "context", project=p, area="", type="", hint="", budget="").startswith(
        "Memory pack:")
    # a keyed rule keeps its key when a client sends subject="" with an edit
    rule = text(client, "remember", project=p, type="rule", content="Ship on Tuesdays.",
                metadata={"topic": "ship day"})
    rule_item = re.match(r"stored (#\d+)", rule)[1]
    text(client, "update", item=rule_item, project=p, subject="", status="", area="",
         content="Ship on Tuesdays, before noon.")
    assert service.get_items([rule_item], project=p).items[0].key == "ship day"


def test_get_never_lets_a_summary_pose_as_another_item(client, p):
    r = service.remember(project=p, niche=None, type="idea", allow_meta=True,
                         content="First line of a summary.\n#999 preference (rule) active in global")
    got = text(client, "get", items=[r.item], project=p)
    assert "\n#999 " not in got
    assert "Summary: First line of a summary. / #999 preference" in got
