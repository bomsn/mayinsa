"""The local tool-call log (local/calls.py): counts, never memory text; whole lines from
every session sharing the file; a bounded size; and never a failed or a stuck call
because of it. DB-free (real processes for the concurrency case)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime

import pytest

from mayinsa import oslock
from mayinsa.local import calls
from mayinsa.models import (
    BoardActionResult,
    BoardItem,
    BoardView,
    ContextMeta,
    ContextPack,
    ContextScope,
    DigestBlock,
    GetResult,
    HandoffActionResult,
    HandoffList,
    HandoffNote,
    ItemPage,
    MemoryItem,
    RememberResult,
    SearchResult,
    WriteStatus,
)


def _lines(folder):
    return [json.loads(x) for x in (folder / calls.FILE).read_text("utf-8").splitlines()]


def test_a_call_is_one_whole_line(tmp_path):
    log = calls.CallLog(tmp_path)
    log.record({"tool": "get", "ok": True, "ms": 1.5, "items": 2})
    log.record({"tool": "list", "ok": False, "error": "NotFound", "ms": 0.4})
    first, second = _lines(tmp_path)
    assert first["tool"] == "get" and first["items"] == 2 and second["error"] == "NotFound"
    datetime.strptime(first["at"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
    assert (tmp_path / calls.FILE).read_bytes().count(b"\n") == 2


def test_the_log_is_rotated_and_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(calls, "MAX_BYTES", 300)
    log = calls.CallLog(tmp_path)
    for n in range(60):
        log.record({"tool": "get", "n": n, "pad": "x" * 40})
    files = sorted(p.name for p in tmp_path.glob("calls*.jsonl"))
    assert files == ["calls.1.jsonl", "calls.2.jsonl", "calls.3.jsonl", "calls.jsonl"]
    kept = [line["n"] for name in ("calls.3.jsonl", "calls.2.jsonl", "calls.1.jsonl",
                                   "calls.jsonl")
            for line in (json.loads(x) for x in (tmp_path / name).read_text("utf-8").splitlines())]
    assert kept == list(range(kept[0], 60)) and kept[0] > 0  # the oldest went, in order
    assert all((tmp_path / name).stat().st_size < 300 + 200 for name in files)


def test_a_log_it_cant_take_or_write_never_holds_up_or_fails_a_call(tmp_path, caplog):
    log = calls.CallLog(tmp_path)
    released = threading.Event()

    def holder():  # another session, stuck while holding the log's lock
        with oslock.exclusive(f"{tmp_path / calls.FILE}.lock") as held:
            assert held
            released.wait(10)

    t = threading.Thread(target=holder)
    t.start()
    time.sleep(0.2)
    calls._warned.clear()
    started = time.perf_counter()
    try:
        log.record({"tool": "get"})
        assert time.perf_counter() - started < 1.5
        assert not (tmp_path / calls.FILE).exists()
        log.record({"tool": "list"})  # said once, not per call
    finally:
        released.set()
        t.join()
    assert sum("can't be written" in r.getMessage() for r in caplog.records) == 1
    # a folder that can't hold the file (a file stands in its place): skipped, no raise
    blocked = tmp_path / "blocked"
    blocked.write_text("not a folder", encoding="utf-8")
    calls.CallLog(blocked).record({"tool": "get"})


def test_concurrent_calls_each_give_up_within_the_wait(tmp_path):
    """Calls of one session queue for the log; each still gives up within the wait of
    its own start, not of its turn (ten at once: about a quarter second, not ten)."""
    log = calls.CallLog(tmp_path)
    released, took = threading.Event(), []

    def holder():
        with oslock.exclusive(f"{tmp_path / calls.FILE}.lock") as held:
            assert held
            released.wait(20)

    def one():
        started = time.perf_counter()
        log.record({"tool": "list"})
        took.append(time.perf_counter() - started)

    t = threading.Thread(target=holder)
    t.start()
    time.sleep(0.2)
    try:
        workers = [threading.Thread(target=one) for _ in range(10)]
        for w in workers:
            w.start()
        for w in workers:
            w.join(20)
    finally:
        released.set()
        t.join()
    assert len(took) == 10 and max(took) < 0.75, took


def test_each_wait_is_bounded_on_its_own(tmp_path):
    """The two waits stop different stalls. This session's own writer stuck (holding the
    thread lock: a slow disk) can't hold a call; and time spent queueing for the thread
    lock counts against the wait for the other sessions' OS lock."""
    log = calls.CallLog(tmp_path)
    log._lock.acquire()  # another call of this session, stuck mid-write...
    stuck = threading.Timer(3.0, log._lock.release)  # ...for 3 s (a broken wait can't hang)
    stuck.start()
    started = time.perf_counter()
    log.record({"tool": "get"})
    took = time.perf_counter() - started
    stuck.join()
    assert took < 0.4, took
    released = threading.Event()

    def holder():  # another session holds the file throughout
        with oslock.exclusive(f"{tmp_path / calls.FILE}.lock") as held:
            assert held
            released.wait(20)

    t = threading.Thread(target=holder)
    t.start()
    time.sleep(0.2)
    log._lock.acquire()
    threading.Timer(0.2, log._lock.release).start()  # this session's turn comes at 0.2 s
    try:
        started = time.perf_counter()
        log.record({"tool": "get"})
        took = time.perf_counter() - started
    finally:
        released.set()
        t.join()
    assert 0.15 < took < 0.38, took  # 0.2 queued + what is left of 0.25, not a fresh 0.25


@pytest.mark.skipif(os.name != "nt", reason="Windows refuses to rename a file held open")
def test_a_rotation_that_cant_move_the_file_loses_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(calls, "MAX_BYTES", 50)
    for name, text in (("calls.1.jsonl", "A\n"), ("calls.2.jsonl", "B\n"),
                       ("calls.3.jsonl", "C\n"), ("calls.jsonl", "D" * 60 + "\n")):
        (tmp_path / name).write_text(text, encoding="utf-8")
    log = calls.CallLog(tmp_path)
    with open(tmp_path / "calls.jsonl", encoding="utf-8"):  # another program reading it
        log.record({"tool": "get", "n": 1})
        log.record({"tool": "get", "n": 2})
    kept = {p.name: p.read_text("utf-8") for p in tmp_path.glob("calls*.jsonl")}
    assert (kept["calls.1.jsonl"], kept["calls.2.jsonl"], kept["calls.3.jsonl"]) == ("A\n", "B\n", "C\n")
    assert kept["calls.jsonl"].count('"tool": "get"') == 2  # appended meanwhile
    log.record({"tool": "get", "n": 3})  # free again: it rotates as it should
    kept = {p.name: p.read_text("utf-8") for p in tmp_path.glob("calls*.jsonl")}
    assert kept["calls.2.jsonl"] == "A\n" and kept["calls.3.jsonl"] == "B\n"
    assert kept["calls.1.jsonl"].startswith("D") and '"n": 3' in kept["calls.jsonl"]


def test_a_rotation_stopped_after_staging_is_finished_never_overwritten(tmp_path, monkeypatch):
    """The current file moved aside, then moving an older one failed (Windows refuses a
    file another program holds): the staged lines must reach calls.1 at the next
    rotation, not be overwritten by the next file staged."""
    monkeypatch.setattr(calls, "MAX_BYTES", 50)
    monkeypatch.setattr(calls, "KEEP", 50)  # room for every file: nothing dropped by design
    log = calls.CallLog(tmp_path)
    real, failing = calls.os.replace, {"on": True}

    def replace(src, dst):
        if failing["on"] and str(src).endswith("calls.1.jsonl"):
            raise PermissionError(13, "in use by another program")
        real(src, dst)

    for n in range(3):
        log.record({"tool": "get", "n": n, "pad": "x" * 40})
    monkeypatch.setattr(calls.os, "replace", replace)
    for n in range(3, 6):
        log.record({"tool": "get", "n": n, "pad": "x" * 40})
    assert (tmp_path / "calls.jsonl.rotating").exists()
    failing["on"] = False
    for n in range(6, 12):
        log.record({"tool": "get", "n": n, "pad": "x" * 40})
    kept = sorted(json.loads(x)["n"] for p in tmp_path.glob("calls*")
                  for x in p.read_text("utf-8").splitlines() if x)
    assert kept == list(range(12)) and not (tmp_path / "calls.jsonl.rotating").exists()


def test_a_missing_folder_is_made_and_each_failure_kind_said(tmp_path, caplog):
    deep = tmp_path / "not" / "yet"
    calls.CallLog(deep).record({"tool": "get"})
    assert (deep / calls.FILE).exists()
    calls._warned.clear()
    blocked = tmp_path / "blocked"
    blocked.write_text("a file where the folder should be", encoding="utf-8")
    calls.CallLog(blocked).record({"tool": "get"})
    calls.CallLog(blocked).record({"tool": "get"})
    log = calls.CallLog(tmp_path / "ok")
    real = calls.oslock.exclusive

    def no_lock(path, wait=0):  # another kind of failure: still said, once
        raise PermissionError("denied")
    calls.oslock.exclusive = no_lock
    try:
        log.record({"tool": "get"})
    finally:
        calls.oslock.exclusive = real
    said = [r.getMessage() for r in caplog.records if "can't be written" in r.getMessage()]
    assert len(said) == 2 and any("PermissionError" in s for s in said)


async def test_a_logged_line_holds_kinds_and_labels_never_words(tmp_path):
    from mcp.server.mcpserver.exceptions import ToolError

    from mayinsa.identity import Caller, acting_as
    from mayinsa.interfaces import mcp_server

    log = calls.CallLog(tmp_path)

    async def refuse_shape(**kwargs):
        raise ToolError("update: give item, and what to change in it")

    async def refuse_core(**kwargs):
        raise ToolError("NotFound: no project 'the secret plan'")

    async def alias(**kwargs):
        return {"deprecated": True, "items": ["the secret plan"]}

    with acting_as(Caller(actor="local", client="Secret Client " + "y" * 50_000)):
        for fn in (refuse_shape, refuse_core):
            with pytest.raises(ToolError):
                await mcp_server._recorded(log, "update")(fn)()
        await mcp_server._recorded(log, "recall")(alias)()
    shape, core, deprecated = _lines(tmp_path)
    assert (shape["error"], core["error"]) == ("ToolError", "NotFound")
    assert "chars" not in deprecated and deprecated["ok"] is True
    assert all(len(x["client"]) <= 32 for x in (shape, core, deprecated))
    assert "secret plan" not in (tmp_path / calls.FILE).read_text("utf-8")


CHILD = r"""
import sys
from pathlib import Path
from mayinsa.local import calls
calls.MAX_BYTES = 20000  # four files hold the 600 lines (~66 KB): rotations, no loss
# Four processes logging in a tight loop starve a waiter past the 0.25 s a real call
# gives its log (its line is then skipped, by design: test_a_log_it_cant_take...); this
# test is about whole lines through rotations, so each waits as long as it takes.
calls._LOCK_WAIT = 30
log = calls.CallLog(Path(sys.argv[1]))
for n in range(150):
    log.record({"tool": "get", "who": sys.argv[2], "n": n, "pad": "y" * 20})
"""


def test_every_session_appends_whole_lines_to_one_file(tmp_path):
    """Several agent sessions (processes) log at once, through rotations: every line is
    whole and none is lost (the cap here keeps them all)."""
    procs = [subprocess.Popen([sys.executable, "-c", CHILD, str(tmp_path), str(i)])
             for i in range(4)]
    for p in procs:
        assert p.wait(120) == 0
    lines = []
    for f in tmp_path.glob("calls*.jsonl"):
        for raw in f.read_text("utf-8").splitlines():
            lines.append(json.loads(raw))  # a torn or interleaved line fails here
    assert sorted((x["who"], x["n"]) for x in lines) == sorted(
        (str(i), n) for i in range(4) for n in range(150))
    assert len(list(tmp_path.glob("calls*.jsonl"))) > 1  # it did rotate meanwhile


async def test_a_call_cancelled_meanwhile_is_logged_too(tmp_path):
    """A client that gives up on a call cancels it; the line is still written (the
    write is shielded), saying how long the call ran and that it was cancelled."""
    import anyio

    from mayinsa.interfaces import mcp_server

    async def slow(**kwargs):
        await anyio.sleep(10)

    tool = mcp_server._recorded(calls.CallLog(tmp_path), "context")(slow)
    with anyio.move_on_after(0.2):
        await tool(hint="never logged")
    (line,) = _lines(tmp_path)
    assert (line["tool"], line["ok"], line["args"]) == ("context", False, ["hint"])
    assert line["error"] == "CancelledError" and 150 <= line["ms"] < 5000


def _item(text: str) -> MemoryItem:
    return MemoryItem(id="v", item="#1", type="t", text=text)


@pytest.mark.parametrize("result, expected", [
    (ContextPack(scope=ContextScope(project="p"), pinned=[_item("a"), _item("b")],
                 digests=[DigestBlock(type="t", n=5, total=9, items=[_item("c")])],
                 matches=[_item("d")],
                 meta=ContextMeta(returned=4, truncated=True, budget_tokens=10, used_tokens=9,
                                  rendered_tokens=99, pinned_max_rules=30,
                                  pinned_max_chars=6000, held_back=3, hint="secret words")),
     {"rules": 2, "held_back": 3, "records": 1, "matches": 1, "references": 0,
      "board": 0, "handoffs": 0, "truncated": True, "rendered_tokens": 99}),
    (BoardView(project="p", as_of=datetime(2026, 12, 8, tzinfo=UTC),
               total=1, active=2, stale=1, blocked=1,
               items=[BoardItem(project="p", item="#1", item_no=1, memory_id="m1",
                                type="idea", kind="item", text="secret words",
                                origin="agent", stage="in_progress", holder="bot",
                                summary="secret words",
                                updated_at=datetime(2026, 12, 8, tzinfo=UTC))]),
     {"items": 1, "active": 2, "stale": 1, "blocked": 1}),
    (BoardActionResult(action="claim", project="p", item="#1", stage="in_progress",
                       holder="bot", summary="secret words", note="secret words"),
     {"action": "claim", "stage": "in_progress"}),
    (HandoffList(project="p", as_of=datetime(2026, 12, 8, tzinfo=UTC),
                 total=1, unread=1,
                 notes=[HandoffNote(id="n1", project="p", origin="agent",
                                    from_agent="bot-a", to_agent="bot-b",
                                    body="secret words",
                                    created_at=datetime(2026, 12, 8, tzinfo=UTC),
                                    expires_at=datetime(2026, 12, 9, tzinfo=UTC))]),
     {"notes": 1, "unread": 1}),
    (HandoffActionResult(action="send", project="p", id="n1", body="secret words"),
     {"action": "send", "already_acked": False}),
    (ItemPage(project="p", total=9, returned=3, next_cursor="c", format="f",
              hidden={"done": 2, "dropped": 1}),
     {"total": 9, "returned": 3, "more": True, "hidden": 3}),
    (SearchResult(project="p", query="secret words", returned=2, more=False, format="f"),
     {"returned": 2, "more": False}),
    (GetResult(not_shown=["#4", "#5"], errors=[{"ref": "#9", "error": "x"}]),
     {"items": 0, "errors": 1, "not_shown": 2, "history_omitted": 0}),
    (RememberResult(status=WriteStatus.deduped, item="#1"), {"status": "deduped", "similar": 0}),
    ([RememberResult(status=WriteStatus.stored), RememberResult(status=WriteStatus.rejected,
                                                                reason="r")],
     {"entries": 2, "statuses": {"rejected": 1, "stored": 1}}),
    ({"forgotten": True, "item": "#3"}, {"forgotten": True}),
    ([{"slug": "a"}, {"slug": "b"}], {"projects": 2}),
    ("text", {}),
])
def test_counts_are_numbers_never_text(result, expected):
    got = calls.counts(result)
    assert got == expected
    assert "secret words" not in json.dumps(got)
