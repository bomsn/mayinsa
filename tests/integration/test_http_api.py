"""The HTTP API (/v1) as programs use it: the same tools as MCP, answering in structured
JSON, with item references in the request body (a '#' can't travel in a URL path).
The routes these replaced keep working, marked deprecated (RFC 9745) with their successor.
"""

from __future__ import annotations

import logging

import pytest

from mayinsa.core import service
from tests.sql import fetch_all, fetch_one
from tests.integration.provenance import saved_on
from tests.scenarios.generators import ideas

_TOKEN = "http-api-secret"
_H = {"Authorization": f"Bearer {_TOKEN}", "User-Agent": "http-test/1.0"}


@pytest.fixture(scope="module")
def client(db):
    import os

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


def post(client, path: str, body: dict, status: int = 200):
    r = client.post(path, headers=_H, json=body)
    assert r.status_code == status, r.text
    return r


def test_items_are_saved_changed_and_withdrawn_by_number(client, project):
    texts = [i.text for i in ideas(3, seed=91)]
    one = post(client, "/v1/remember", {"project": project, "type": "idea", "content": texts[0],
                                        "fields": {"impact": 4, "effort": 2, "confidence": 3},
                                        "body": "Why: agencies asked twice."}).json()
    assert one["status"] == "stored" and one["item"] == "#1"
    batch = post(client, "/v1/remember", {"project": project, "entries": [
        {"type": "idea", "content": texts[1]},
        {"type": "idea", "content": texts[2], "created_by": "someone-else"},
    ]}).json()["results"]
    assert [r["status"] for r in batch] == ["stored", "rejected"]
    assert "'created_by'" in batch[1]["reason"]
    assert {r["created_by"] for r in fetch_all(
        "SELECT m.created_by FROM fg_memories m JOIN fg_projects p ON p.id = m.project_id "
        "WHERE p.slug = %s", (project,))} == {"token"}
    post(client, "/v1/remember", {"project": project, "type": "idea", "content": "x",
                                  "entries": [{"type": "idea", "content": "y"}]}, status=400)

    changed = post(client, "/v1/update", {"item": "#1", "project": project, "status": "active",
                                          "fields": {"impact": 5}}).json()
    assert changed["status"] == "updated" and changed["item"] == "#1"
    post(client, "/v1/update", {"item": "#1", "content": "no project"}, status=400)
    post(client, "/v1/update", {"item": "#99", "project": project, "status": "done"}, status=404)

    gone = post(client, "/v1/forget", {"item": "#2", "project": project,
                                       "reason": "duplicate"}).json()
    assert gone["forgotten"] is True and gone["item"] == "#2"
    assert fetch_one("SELECT detail->>'note' AS r FROM fg_audit_log WHERE action = "
                     "'forget_soft' AND memory_id = %s", (gone["id"],))["r"] == "duplicate"


def test_reads_mirror_the_mcp_tools(client, project):
    a = service.remember(project=project, niche=None, type="idea", content=ideas(2, seed=92)[0].text,
                         fields={"impact": 5, "effort": 1, "confidence": 4})
    b = service.remember(project=project, niche=None, type="idea", content=ideas(2, seed=92)[1].text)
    page = post(client, "/v1/list", {"project": project, "kind": "item"}).json()
    assert page["total"] == 2 and [line.split(" ")[0] for line in page["items"]] == [b.item, a.item]
    assert "entries" not in page  # the structured lines are the API's; entries stay in-process
    ranked = post(client, "/v1/list", {"project": project, "sort": "roi"}).json()
    assert (ranked["by"], ranked["scored"], ranked["unscored"]) == ("roi", 1, 1)
    projects = post(client, "/v1/list", {}).json()
    assert any(p["slug"] == project for p in projects)
    # a client that sends "" for every field asks for the same thing
    assert post(client, "/v1/list", {"project": "", "kind": "", "type": "", "status": "",
                                     "niche": "", "group_by": "", "cursor": "",
                                     "sort": ""}).json() == projects
    post(client, "/v1/list", {"kind": "item"}, status=400)
    post(client, "/v1/list", {"project": "", "kind": "item"}, status=400)
    # a number sent as "" is not given, as on MCP: the default applies
    assert post(client, "/v1/list", {"project": project, "kind": "item", "budget": ""}
                ).json()["total"] == 2
    assert post(client, "/v1/context", {"project": project, "budget": ""}).status_code == 200
    post(client, "/v1/list", {"project": project, "budget": "lots"}, status=422)
    post(client, "/v1/list", {"project": project, "sort": "nope"}, status=400)

    word = max(ideas(2, seed=92)[0].text.split(), key=len).strip(".,")
    found = post(client, "/v1/search", {"project": project, "query": word}).json()
    assert any(line.startswith(a.item + " idea open") for line in found["items"])
    got = post(client, "/v1/get", {"items": [a.item, "#99"], "project": project,
                                   "history": True}).json()
    assert got["items"][0]["item"] == a.item and got["items"][0]["roi"] == 20
    assert got["errors"] == [{"ref": "#99", "error": "no item #99 in this project"}]
    # numbers sent as "" take their defaults on every current route
    blank = post(client, "/v1/search", {"project": project, "query": word, "limit": ""}).json()
    assert blank["items"] == found["items"]
    assert post(client, "/v1/get", {"items": [a.item], "project": project, "budget": ""}
                ).json()["items"][0]["item"] == a.item
    pack = post(client, "/v1/context", {"project": project}).json()
    assert pack["meta"]["rendered_tokens"] > 0 and pack["meta"]["pinned_global_max_chars"] == 4000
    # programs get the provenance as fields: origin, this version's save time, client
    rule = post(client, "/v1/remember", {"project": project, "type": "decision",
                                         "content": "Postgres is the hosted store.",
                                         "metadata": {"topic": "db"},
                                         "body": "One database to back up."}).json()
    [pinned] = [i for i in post(client, "/v1/context", {"project": project}).json()["pinned"]
                if i["item"] == rule["item"]]
    assert (pinned["origin"], pinned["client"], pinned["body_chars"]) == ("user", "http-test/1.0", 24)
    assert pinned["saved_at"].startswith(saved_on(rule["id"]))


def test_replaced_routes_still_work_and_say_what_replaced_them(client, project, caplog):
    caplog.set_level(logging.WARNING, logger="mayinsa.interfaces.http_api")
    saved = post(client, "/v1/remember", {"project": project, "type": "idea",
                                          "content": ideas(1, seed=93)[0].text}).json()
    for path, body, successor in (
            (f"/v1/update/{saved['id']}", {"content": "Edited by the old route."}, "/v1/update"),
            ("/v1/recall", {"project": project, "query": "edited"}, "/v1/search"),
            ("/v1/find_claims", {"project": project, "topic": "edited"}, "/v1/search"),
    ):
        r = post(client, path, body)
        # deprecated since the release that served their successors, 2026-10-10
        assert r.headers["Deprecation"] == "@1791590400"
        assert r.headers["Link"] == f'<{successor}>; rel="successor-version"'
        if path.startswith("/v1/update/"):  # the old write answer exactly: no new keys
            assert set(r.json()) == {"status", "id", "item", "reason", "superseded_id",
                                     "replaced", "moved_from_niche", "followed_to", "similar",
                                     "note"}
    assert post(client, "/v1/recall", {"project": project, "query": "edited"}).json()["returned"] == 1
    r = client.post(f"/v1/forget/{saved['id']}", headers=_H)
    assert r.status_code == 200 and r.json()["forgotten"] is True
    assert r.headers["Link"] == '</v1/forget>; rel="successor-version"'
    logged = [m.getMessage() for m in caplog.records]
    assert "deprecated HTTP route /v1/forget/{memory_id} called (actor=token, " \
           "client=http-test/1.0)" in logged
    # the routes that still name what they serve are not deprecated
    assert "Deprecation" not in client.get(f"/v1/projects/{project}/types", headers=_H).headers


def test_bad_input_is_refused_by_name_and_one_bad_entry_sinks_nothing(client, project, monkeypatch):
    from datetime import datetime

    from mayinsa import config

    texts = [i.text for i in ideas(3, seed=96)]
    nul = post(client, "/v1/remember", {"project": project, "type": "idea", "content": texts[0],
                                        "metadata": {"a\u0000b": 1}}).json()
    assert nul["status"] == "rejected" and "NUL" in nul["reason"]
    # an entry the server can't store fails alone; the others are saved
    results = service.remember_many(project, [
        {"type": "idea", "content": texts[0]},
        {"type": "idea", "content": texts[1], "metadata": {"when": datetime(2026, 10, 5)}},
        {"type": "idea", "content": texts[2]},
    ])
    assert [r.status.value for r in results] == ["stored", "rejected", "stored"]
    assert "not saved" in results[1].reason and "other entries are unaffected" in results[1].reason
    # a forget reason is free text for the audit trail: a stray NUL never fails the call
    gone = post(client, "/v1/forget", {"item": results[0].item, "project": project,
                                       "reason": "dup\u0000licate"}).json()
    assert fetch_one("SELECT detail->>'note' AS n FROM fg_audit_log WHERE memory_id = %s "
                     "AND action = 'forget_soft'", (gone["id"],))["n"] == "duplicate"
    # the audit marker for a refused hard delete keeps its meaning
    monkeypatch.setenv("ALLOW_HARD_DELETE", "false")
    config.get_settings.cache_clear()
    try:
        kept = post(client, "/v1/forget", {"item": results[2].item, "project": project,
                                           "hard": True}).json()
    finally:
        monkeypatch.delenv("ALLOW_HARD_DELETE")
        config.get_settings.cache_clear()
    assert kept["forgotten"] is True and kept["hard_delete_disabled"] is True
    assert fetch_one("SELECT detail->>'reason' AS r FROM fg_audit_log WHERE memory_id = %s "
                     "AND action = 'forget_soft'", (kept["id"],))["r"] == "hard_delete_disabled"



def test_a_deprecated_route_marks_its_errors_too(client):
    r = client.post("/v1/update/00000000-0000-0000-0000-000000000000", headers=_H,
                    json={"content": "x"})
    assert r.status_code == 404
    assert r.headers["Deprecation"] == "@1791590400"
    assert r.headers["Link"] == '</v1/update>; rel="successor-version"'


def test_a_deprecated_route_marks_and_logs_a_rejected_request(client, caplog):
    caplog.set_level(logging.WARNING, logger="mayinsa.interfaces.http_api")
    r = client.post("/v1/recall", headers=_H, json={"query": "no project given"})
    assert r.status_code == 422
    assert r.headers["Deprecation"] == "@1791590400"
    assert r.headers["Link"] == '</v1/search>; rel="successor-version"'
    assert any("deprecated HTTP route /v1/recall called" in m.getMessage() for m in caplog.records)
    # a current route's validation error carries no deprecation
    assert "Deprecation" not in client.post("/v1/search", headers=_H, json={}).headers


def test_a_blank_user_agent_names_no_client(client, project):
    saved = client.post("/v1/remember", json={"project": project, "type": "idea",
                                              "content": ideas(1, seed=97)[0].text},
                        headers={**_H, "User-Agent": "   "}).json()
    assert fetch_one("SELECT client FROM fg_memories WHERE id = %s", (saved["id"],))["client"] is None
