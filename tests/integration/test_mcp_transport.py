"""The MCP endpoint as connected clients reach it: JSON-RPC over stateless streamable
HTTP at /mcp, through the bearer middleware, on the SDK version the build pins.

Hosted connectors still speak the initialize-handshake protocol revisions; dropping any
of them would disconnect live clients, so each is exercised here.
"""

from __future__ import annotations

import os

import pytest

from mayinsa.core import service
from mayinsa.names import APP
from tests.integration.provenance import live_id, saved_on

_TOKEN = "mcp-transport-secret"
_HEADERS = {"Authorization": f"Bearer {_TOKEN}", "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream"}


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


def _rpc(client, method: str, params: dict | None = None, *, path: str = "/mcp") -> dict:
    r = client.post(path, headers=_HEADERS,
                    json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
    assert r.status_code == 200, r.text
    return r.json()


def call_text(client, name: str, **arguments) -> str:
    """A tools/call; returns the one text block the model reads (no structured copy)."""
    result = _rpc(client, "tools/call", {"name": name, "arguments": arguments})["result"]
    assert result["isError"] is False, result
    assert "structuredContent" not in result
    assert len(result["content"]) == 1 and result["content"][0]["type"] == "text"
    return result["content"][0]["text"]


@pytest.mark.parametrize("version", ["2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"])
def test_every_handshake_revision_still_connects(client, version):
    init = _rpc(client, "initialize", {"protocolVersion": version, "capabilities": {},
                                       "clientInfo": {"name": "test", "version": "0"}})
    assert init["result"]["protocolVersion"] == version
    assert init["result"]["serverInfo"]["name"] == APP
    # the protocol requires a version; strict clients reject an empty one
    import importlib.metadata
    assert init["result"]["serverInfo"]["version"] == importlib.metadata.version(APP)
    assert "context(" in init["result"]["instructions"]
    # after the handshake, clients send the negotiated version on every request
    r = client.post("/mcp", headers={**_HEADERS, "MCP-Protocol-Version": version},
                    json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert r.status_code == 200, r.text
    assert "remember" in {t["name"] for t in r.json()["result"]["tools"]}


def test_no_app_can_hold_a_request_open_to_listen_for_changes(client):
    """A listener keeps its request for hours; LIMIT_CONCURRENCY of them shut everybody else
    out. The tools never change while a server runs, so none is offered and none is accepted."""
    from mcp_types import CLIENT_CAPABILITIES_META_KEY, PROTOCOL_VERSION_META_KEY
    version = "2026-07-28"

    def ask(method: str, **params):
        meta = {PROTOCOL_VERSION_META_KEY: version, CLIENT_CAPABILITIES_META_KEY: {}}
        return client.post(
            "/mcp", headers={**_HEADERS, "MCP-Protocol-Version": version, "Mcp-Method": method},
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": {"_meta": meta, **params}})

    offered = ask("server/discover")
    assert offered.status_code == 200, offered.text
    capabilities = offered.json()["result"]["capabilities"]
    assert "tools" in capabilities
    assert not [c for c, o in capabilities.items() if o.get("listChanged") or o.get("subscribe")]

    refused = ask("subscriptions/listen", notifications={"toolsListChanged": True})
    assert refused.status_code == 404, refused.text
    assert refused.json()["error"]["message"]


def test_bare_path_reaches_the_app_without_a_redirect(client):
    # Hosted connectors drop the Authorization header on a 307, so /mcp must not redirect.
    r = client.post("/mcp", headers=_HEADERS, follow_redirects=False,
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 200
    assert "context" in {t["name"] for t in r.json()["result"]["tools"]}


def test_tool_results_carry_item_references(client, project):
    from tests.sql import fetch_one

    import re

    service.create_type(project, "rule", kind="rule", subject_keys=["topic"])
    saved = call_text(client, "remember", project=project, type="rule",
                      content="Tone is warm, direct and evidence-first.",
                      metadata={"topic": "tone"}, origin="user")
    assert re.fullmatch(r"stored #1\nnote: no reason saved: .*", saved), saved
    saved_id = live_id(project, 1)
    assert saved_id not in saved  # an id of ours says nothing to an app, and stays here
    # who wrote it comes from the credential and the request, through the SDK's task group
    row = fetch_one("SELECT created_by, client FROM fg_memories WHERE id = %s", (saved_id,))
    assert row == {"created_by": "token", "client": "testclient"}
    pack = call_text(client, "context", project=project)
    day = saved_on(saved_id)
    assert f"\n#1 rule: Tone is warm, direct and evidence-first. [user {day} via testclient]\n" in pack


def test_core_errors_come_back_as_a_readable_result(client, project):
    service.create_niche(project, "gtm/reddit")
    # the tools report a refusal as a tool error, which clients hand the model as such
    result = _rpc(client, "tools/call", {"name": "context", "arguments": {
        "project": "no-such-project-zx"}})["result"]
    assert result["isError"] is True
    assert "NotFound" in result["content"][0]["text"]
    result = _rpc(client, "tools/call", {"name": "search_memory", "arguments": {
        "project": project, "query": "tone", "area": "gtm/redit"}})["result"]
    assert result["isError"] is True
    assert "NotFound" in result["content"][0]["text"] and "gtm/reddit" in result["content"][0]["text"]


def test_invalid_arguments_are_a_tool_error_not_a_crash(client):
    result = _rpc(client, "tools/call", {"name": "context", "arguments": {}})["result"]
    assert result["isError"] is True and "project" in result["content"][0]["text"]
