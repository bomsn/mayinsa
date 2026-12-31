"""The local tool-call log as a real session leaves it: the `mcp` command as its own
process, driven by the MCP SDK's client. Every call is one line of counts in the data
directory; no word of memory, nor of what the agent asked, is in it."""

from __future__ import annotations

import json

from tests.integration.test_mcp_stdio import Session, _cli, _env, _session

CONTENT = "Zebra-crossing metaphors confuse the onboarding flow."
BODY = "Quokka telemetry says so. " * 500  # 13,000 chars: two overflow get's budget
HINT = "flamingo onboarding"


async def test_a_session_leaves_counts_and_no_memory_text(tmp_path):
    data, repo = tmp_path / "data", tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    assert _cli(data, repo, "bind", "acme").returncode == 0
    seen: dict[str, str] = {}

    async def body(m: Session) -> None:
        for n in range(2):
            err, saved = await m.call("remember", type="idea", content=f"{CONTENT} ({n})",
                                      body=BODY)
            assert not err and saved.split("\n")[0] == f"stored #{n + 1}", saved
        err, _ = await m.call("context", hint=HINT)
        assert not err
        err, got = await m.call("get", items=["#1", "#2"], budget=2000)
        assert not err and "Not shown, over this answer's token budget: #2" in got
        seen["get"] = got
        err, _ = await m.call("context", project="no-such-project")
        assert err
        err, _ = await m.call("list", kind="item")
        assert not err

    await _session(repo, _env(data), body)
    raw = (data / "calls.jsonl").read_text(encoding="utf-8")
    lines = [json.loads(x) for x in raw.splitlines()]
    assert [x["tool"] for x in lines] == ["remember", "remember", "context", "get", "context",
                                          "list"]
    for word in ("Zebra", "Quokka", "flamingo", "no-such-project", "acme"):
        assert word not in raw, word  # no memory text, no query, no argument value
    remember, _, pack, get, refused, listed = lines
    assert remember["args"] == ["body", "content", "type"] and remember["status"] == "stored"
    # the client as every read labels it (render.client_label): bounded, its own words
    assert remember["client"] == "stdio-test" and remember["ok"] is True
    assert pack["args"] == ["hint"] and pack["rendered_tokens"] > 0 and "held_back" in pack
    assert (get["items"], get["not_shown"], get["errors"]) == (1, 1, 0)
    assert get["args"] == ["budget", "items"] and get["chars"] == len(seen["get"])
    assert (refused["ok"], refused["error"], refused["args"]) == (False, "NotFound", ["project"])
    assert (listed["total"], listed["returned"], listed["more"]) == (2, 2, False)
    assert all(x["ms"] >= 0 for x in lines)


async def test_the_log_can_be_turned_off(tmp_path):
    data, repo = tmp_path / "data", tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)

    async def body(m: Session) -> None:
        assert not (await m.call("list"))[0]

    await _session(repo, _env(data, CALL_LOG="off"), body)
    assert (data / "memory.db").exists() and not (data / "calls.jsonl").exists()
