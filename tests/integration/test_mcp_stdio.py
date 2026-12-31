"""The local MCP server as a client on this machine starts it: the `mcp` command as its own
OS process, spoken to over stdin/stdout by the MCP SDK's client, which (like Codex)
passes the server only a short list of environment variables plus what its config sets.

What is asserted is what the agent reads, and the rows the store keeps.
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path

import anyio
import pytest
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.types import Implementation

from mayinsa.migrate_sqlite import shipped_level
from mayinsa.names import APP, BINDING_FILE, DATA_DIR_ENV, PROJECT_ENV

SERVER = [sys.executable, "-m", "mayinsa.interfaces.cli"]


def _env(data: Path, **extra: str) -> dict[str, str]:
    return {DATA_DIR_ENV: str(data), "PYTHONIOENCODING": "utf-8", **extra}


def _cli(data: Path, cwd: Path, *args: str) -> subprocess.CompletedProcess:
    import os

    env = {k: v for k, v in os.environ.items()
           if k not in ("DATABASE_URL", PROJECT_ENV, "CLAUDE_PROJECT_DIR")}
    return subprocess.run([*SERVER, *args], cwd=cwd, env={**env, **_env(data)},
                          capture_output=True, text=True, encoding="utf-8", timeout=120)


class Session:
    def __init__(self, s: ClientSession, instructions: str, tools: dict) -> None:
        self.s, self.instructions, self.tools = s, instructions, tools

    async def call(self, name: str, **args) -> tuple[bool, str]:
        r = await self.s.call_tool(name, args)
        return bool(r.is_error), "\n".join(c.text for c in r.content if hasattr(c, "text"))


async def _session(cwd: Path, env: dict[str, str], body) -> None:
    params = StdioServerParameters(command=SERVER[0], args=[*SERVER[1:], "mcp"], cwd=str(cwd),
                                   env=env)
    with anyio.fail_after(90):
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write, client_info=Implementation(
                    name="stdio-test", version="1.0")) as s:
                init = await s.initialize()
                tools = {t.name: t.input_schema for t in (await s.list_tools()).tools}
                await body(Session(s, init.instructions, tools))


class RawServer:
    """The `mcp` command spoken to line by line, for an environment the SDK's client
    can't give it (it always adds its own list of variables). stderr goes to a file:
    a pipe nobody reads fills up and stops the server mid-write, and the test with it.
    Every read has a deadline, and a server that ended is reported with its log."""

    def __init__(self, cwd: Path, env: dict[str, str], log: Path) -> None:
        import queue
        import threading

        self.log_path = log
        self._log = open(log, "w", encoding="utf-8")
        self.proc = subprocess.Popen([*SERVER, "mcp"], cwd=cwd, env=env,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=self._log, text=True, encoding="utf-8")
        self._lines: queue.Queue = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        for line in self.proc.stdout:
            self._lines.put(line)
        self._lines.put(None)

    def send(self, message: dict) -> None:
        import json

        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()

    def answer(self, timeout: float = 60) -> dict:
        import json
        import queue
        import time

        deadline = time.monotonic() + timeout
        while True:
            try:
                line = self._lines.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                pytest.fail(f"no answer in {timeout}s; server log:\n{self.log()}")
            if line is None:
                pytest.fail(f"the server ended (exit {self.proc.wait(10)}); its log:\n"
                            f"{self.log()}")
            message = json.loads(line)
            if "id" in message:
                return message

    def handshake(self) -> dict:
        self.send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-11-25", "capabilities": {},
            "clientInfo": {"name": "raw", "version": "1"}}})
        init = self.answer()
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return init

    def log(self) -> str:
        self._log.flush()
        return self.log_path.read_text(encoding="utf-8", errors="replace")[-4000:]

    def close(self, timeout: float = 15) -> float:
        """Close stdin (the client leaving); the seconds the server took to end."""
        import time

        left = time.monotonic()
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=timeout)
        finally:
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait(10)
            self._log.close()
        return time.monotonic() - left


def _rows(db: Path, sql: str) -> list[tuple]:
    conn = sqlite3.connect(db)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _id_in(data: Path, project: str) -> str:
    """The version id of the one memory a project holds."""
    [(found,)] = _rows(data / "memory.db", "SELECT m.id FROM fg_memories m JOIN fg_projects p ON "
                                           f"p.id = m.project_id WHERE p.slug = '{project}'")
    return found


@pytest.fixture
def repo(tmp_path) -> Path:
    root = tmp_path / "acme-repo"
    (root / ".git").mkdir(parents=True)
    (root / "src" / "deep").mkdir(parents=True)
    return root


async def test_a_bound_folders_session_leaves_project_out_and_writes_as_the_local_user(
        tmp_path, repo):
    data = tmp_path / "data"
    bound = _cli(data, repo / "src", "bind", "acme")
    assert bound.returncode == 0, bound.stderr
    assert (repo / BINDING_FILE).read_text(encoding="utf-8").endswith('project = "acme"\n')
    # Claude Code names the project root; the process itself starts elsewhere, in a folder
    # whose .env names some other application's database
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / ".env").write_text("DATABASE_URL=postgresql://app:pw@127.0.0.1:1/app\n")

    async def body(m: Session) -> None:
        assert m.instructions.startswith('This memory lives on this machine. This folder is '
                                       'bound to project "acme": leave project out to use it, '
                                       "or name another one.")
        for tool in ("context", "remember", "search_memory"):
            assert "project" in m.tools[tool]["properties"]
            assert "project" not in m.tools[tool].get("required", []), tool
        err, saved = await m.call("remember", type="idea",
                                  content="Show which agent sessions hold the store open.")
        assert (err, saved.split("\n")[0]) == (False, "stored #1")
        err, got = await m.call("get", items=["#1"])
        assert not err and got.startswith("#1 idea (item) open in acme\n")
        assert got.splitlines()[2].endswith("; origin agent, via stdio-test")
        err, listed = await m.call("list", kind="item")
        assert not err and listed.startswith("Items in acme: 1 in all")
        err, projects = await m.call("list")
        assert not err and projects.startswith("Projects (2)")
        err, found = await m.call("search_memory", query="agent sessions")
        assert not err and "#1 idea open" in found
        # a project named on the call wins, and a version id is never narrowed to the
        # bound project (it names its own)
        err, side = await m.call("remember", project="side", type="idea", create_missing=True,
                                 origin="user",
                                 content="A side project's idea, named on the call.")
        assert not err and side.split("\n")[0] == "stored #1"
        err, got = await m.call("get", items=[_id_in(data, "side")])
        assert not err and got.startswith("side#1 idea (item) open in side\n")
        err, pack = await m.call("context", hint="store open")
        assert not err and pack.startswith('Memory pack: acme (hint "store open")')
        assert set(m.tools) == {"context", "remember", "update", "list", "search_memory",
                                "get", "forget"}

    await _session(elsewhere, _env(data, CLAUDE_PROJECT_DIR=str(repo / "src" / "deep")), body)
    db = data / "memory.db"
    assert sorted(_rows(db, "SELECT p.slug, m.item_no, m.origin, m.client, m.created_by "
                            "FROM fg_memories m JOIN fg_projects p ON p.id = m.project_id")) == [
        ("acme", 1, "agent", "stdio-test/1.0", "local"),
        ("side", 1, "user", "stdio-test/1.0", "local")]


async def test_a_bare_number_is_the_bound_projects_and_never_narrows_another_reference(
        tmp_path, repo):
    data = tmp_path / "data"
    assert _cli(data, repo, "bind", "acme").returncode == 0

    async def body(m: Session) -> None:
        err, mine = await m.call("remember", type="idea",
                                 content="An idea of the bound project about release notes.")
        assert not err and mine.split("\n")[0] == "stored #1"
        err, side = await m.call("remember", project="side", type="idea", create_missing=True,
                                 content="An idea of the side project about invoice exports.")
        assert not err, side
        side_id = _id_in(data, "side")
        # a bare #1 and another project's version id, side by side: each is its own
        err, got = await m.call("get", items=["#1", side_id])
        assert not err, got
        assert got.startswith("acme#1 idea (item) open in acme\n")
        assert "\nside#1 idea (item) open in side\n" in got
        # merged_into "#1" is the bound project's #1, so merging side's item into it is
        # refused, never quietly read as side#1
        err, merged = await m.call("update", item=side_id, merged_into="#1")
        assert err and "are in different projects; only items of one project merge" in merged
        err, still = await m.call("get", items=[side_id])
        assert not err and "merged" not in still.split("\n", 1)[0]
        # "null" is a project's name, not "left out" (the SDK parses JSON in strings)
        err, named = await m.call("remember", project="null", type="idea", create_missing=True,
                                  content="An idea of the project literally named null.")
        assert not err, named
        err, got = await m.call("get", items=["null#1"])
        assert not err and got.startswith("null#1 idea (item) open in null\n")

    await _session(repo, _env(data), body)


async def test_a_binding_made_during_a_session_applies_to_its_next_call(tmp_path, repo):
    data = tmp_path / "data"
    assert _cli(data, repo, "bind", "acme").returncode == 0

    async def body(m: Session) -> None:
        err, first = await m.call("remember", type="idea",
                                  content="Written while the folder is bound to acme.")
        assert not err
        rebound = await anyio.to_thread.run_sync(lambda: _cli(data, repo, "bind", "beta"))
        assert rebound.returncode == 0 and "(was acme)" in rebound.stdout
        err, second = await m.call("remember", type="idea",
                                   content="Written after the folder was bound to beta.")
        assert not err and second.split("\n")[0] == "stored #1"
        err, listed = await m.call("list", kind="item")
        assert not err and listed.startswith("Items in beta: 1 in all")

    await _session(repo, _env(data), body)
    db = data / "memory.db"
    assert sorted(_rows(db, "SELECT p.slug, substr(m.content, 1, 30) FROM fg_memories m "
                            "JOIN fg_projects p ON p.id = m.project_id")) == [
        ("acme", "Written while the folder is bo"), ("beta", "Written after the folder was b")]


async def test_a_call_while_the_store_is_prepared_waits_for_it(tmp_path):
    """The handshake doesn't wait for preparing (a client gives a starting server
    seconds); a tool call does, and then works."""
    from mayinsa import oslock
    from mayinsa.local import startup

    data = tmp_path / "data"
    data.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    hold = oslock.exclusive(startup.lock_path(str(data / "memory.db")))
    assert hold.__enter__()  # another client is preparing the file
    held = [True]

    def release() -> None:
        if held[0]:
            held[0] = False
            hold.__exit__(None, None, None)

    try:
        async def body(m: Session) -> None:
            assert "remember" in m.tools  # answered while the store is still locked
            result: dict = {}

            async def call() -> None:
                result["list"] = await m.call("list")

            async with anyio.create_task_group() as tg:
                tg.start_soon(call)
                await anyio.sleep(1.5)
                assert "list" not in result  # waiting, not failing
                # a wrong call is told so at once: the tool is found and its arguments
                # checked before the store is waited for
                with anyio.fail_after(5):
                    err, bad = await m.call("get")
                assert err and "items" in bad and "Field required" in bad
                release()
            err, text = result["list"]
            assert not err and text.startswith("Projects (1)")

        await _session(work, _env(data), body)
    finally:
        release()


async def test_a_start_that_failed_is_tried_again_by_the_next_call(tmp_path):
    data = tmp_path / "data"
    work = tmp_path / "work"
    work.mkdir()
    assert _cli(data, work, "list").returncode == 0
    db = data / "memory.db"

    def user_version(n: int) -> None:
        conn = sqlite3.connect(db)
        conn.execute(f"PRAGMA user_version = {n}")
        conn.close()

    user_version(99)

    async def body(m: Session) -> None:
        err, text = await m.call("list")
        assert err and text.startswith("Error executing tool list: StoreNotReady: database "
                                       "schema is at level 99")
        await anyio.to_thread.run_sync(user_version, shipped_level())  # put right while the session runs
        err, text = await m.call("list")
        assert not err and text.startswith("Projects (1)")

    await _session(work, _env(data), body)


def test_a_server_whose_settings_cant_be_read_still_answers_and_says_why(tmp_path):
    """Unreadable/corrupt settings file: the settings can't be resolved. The server still
    answers the handshake, and each tool call says why, instead of a process the client
    only sees die at launch."""
    import os

    data = tmp_path / "data"
    data.mkdir()
    (data / "config.env").write_bytes(b"PINNED_MAX_RULES=7\nNOTE=caf\xe9\n")
    env = {k: v for k, v in os.environ.items()
           if k in ("PATH", "SYSTEMROOT", "PATHEXT", "TEMP", "TMP", "COMSPEC")}
    env.update({DATA_DIR_ENV: str(data), "PYTHONIOENCODING": "utf-8",
                "PYTHONPATH": os.pathsep.join(sys.path)})
    work = tmp_path / "work"
    work.mkdir()
    server = RawServer(work, env, tmp_path / "server.log")
    try:
        assert server.handshake()["result"]["serverInfo"]["name"] == APP
        server.send({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                     "params": {"name": "list", "arguments": {}}})
        result = server.answer()["result"]
        text = result["content"][0]["text"]
        assert result["isError"] and text.startswith("Error executing tool list: StoreNotReady: ")
        assert "not UTF-8" in text and text.endswith(f"the user can run `{APP} doctor`")
    finally:
        server.close()


def test_a_server_whose_client_left_while_it_waited_ends_at_once(tmp_path):
    """Waiting for the store holds no thread a process exit has to join: a client that
    closes the session while another client prepares the file leaves no server behind."""
    import os
    import time

    from mayinsa import oslock
    from mayinsa.local import startup

    data = tmp_path / "data"
    data.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    env = {k: v for k, v in os.environ.items() if k != "DATABASE_URL"}
    env.update(_env(data))
    with oslock.exclusive(startup.lock_path((data / "memory.db").as_posix())) as held:
        assert held
        server = RawServer(work, env, tmp_path / "server.log")
        try:
            server.handshake()
            server.send({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                         "params": {"name": "list", "arguments": {}}})
            time.sleep(1.0)  # the call waits on the store
        finally:
            took = server.close(timeout=15)  # the client goes away
        assert server.proc.returncode is not None and took < 10, server.log()


def test_settings_that_cant_be_read_are_said_by_every_local_entry_point(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "config.env").write_bytes(b"PINNED_MAX_RULES=7\nNOTE=caf\xe9\n")  # Latin-1
    work = tmp_path / "work"
    work.mkdir()
    for args in (["list"], ["doctor"]):
        r = _cli(data, work, *args)
        assert r.returncode == 1 and "Traceback" not in r.stderr + r.stdout
        assert "config.env is not UTF-8 text" in r.stderr + r.stdout, args

    async def body(m: Session) -> None:
        err, text = await m.call("list")
        assert err and "StoreNotReady: " in text and "config.env is not UTF-8 text" in text

    anyio.run(_session, work, _env(data), body)


def test_a_piped_cli_speaks_utf8_whatever_the_console_code_page(tmp_path):
    """An agent reads the CLI through a pipe; on Windows a pipe defaults to the ANSI code
    page, which can't hold most of the world's text."""
    import os

    data = tmp_path / "data"
    work = tmp_path / "work"
    work.mkdir()
    text = "Ship the café menu in 日本語 too ✓"
    env = {k: v for k, v in os.environ.items() if k not in (
        "DATABASE_URL", "PYTHONIOENCODING", "PYTHONUTF8")}
    env[DATA_DIR_ENV] = str(data)

    def cli(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run([*SERVER, *args], cwd=work, env=env, capture_output=True,
                              timeout=120)

    assert cli("remember", "uni", "idea", text, "--create-missing").returncode == 0
    found = cli("search", "uni", "café")
    assert found.returncode == 0, found.stderr.decode("utf-8", "replace")
    assert text in found.stdout.decode("utf-8")


def test_a_cli_start_that_cant_prepare_the_store_says_why_without_a_traceback(tmp_path):
    taken = tmp_path / "not-a-folder"
    taken.write_text("a file where the data dir would go")
    work = tmp_path / "work"
    work.mkdir()
    r = _cli(taken, work, "list")
    assert r.returncode == 1
    assert r.stderr.rstrip().endswith(f"(`{APP} doctor` checks the install)")
    assert "Traceback" not in r.stderr


async def test_an_unbound_folder_asks_for_a_project_and_says_how_to_bind(tmp_path):
    work = tmp_path / "scratch"
    work.mkdir()

    async def body(m: Session) -> None:
        assert m.instructions.startswith("This memory lives on this machine. No project is bound "
                                         "to this folder: pass project, or ask the user to run "
                                         f"`{APP} bind <project>` here.")
        err, text = await m.call("remember", type="idea", content="Where does this go?")
        assert err and text == (f"Error executing tool remember: InvalidInput: no project is "
                                f"bound to {work}: pass project, or bind this folder with "
                                f"`{APP} bind <project>` (it writes {BINDING_FILE})")
        err, text = await m.call("list", kind="item")
        assert err and "no project is bound to" in text
        err, text = await m.call("remember", project="named", type="idea",
                                 create_missing=True, content="Named on the call, it works.")
        assert not err and text.startswith("stored #1")

    await _session(work, _env(tmp_path / "data"), body)


async def test_a_store_a_newer_build_migrated_is_refused_in_words_and_left_alone(tmp_path):
    data = tmp_path / "data"
    work = tmp_path / "work"
    work.mkdir()
    assert _cli(data, work, "list").returncode == 0  # a start creates the file
    db = data / "memory.db"
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA user_version = 99")  # what a newer release would leave
    conn.close()
    before = db.read_bytes()

    async def body(m: Session) -> None:
        assert "remember" in m.tools  # the handshake and the tool list still answer
        err, text = await m.call("list")
        assert err and text.startswith("Error executing tool list: StoreNotReady: database "
                                       "schema is at level 99 but "
                                       f"this build only knows up to {shipped_level()}")
        assert text.endswith(f"the user can run `{APP} doctor`")

    await _session(work, _env(data), body)
    assert db.read_bytes() == before
    cli = _cli(data, work, "list")
    assert cli.returncode == 1 and "SchemaTooNew: database schema is at level 99" in cli.stderr
    doctor = _cli(data, work, "doctor")
    assert doctor.returncode == 1
    assert "fail  schema" in doctor.stdout and "another release made it" in doctor.stdout
