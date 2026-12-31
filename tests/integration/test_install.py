"""``install`` end to end: the installed command writes real config files in a
throwaway home, and the commands it wrote, started the way each client starts them
(Claude Code's exec form, Codex's shell, an MCP server under Codex's reduced
environment), all use one store and one project, even where their own environment would
resolve another data folder. Real processes only; no client runs here."""

import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import anyio
import pytest
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from mayinsa import names
from mayinsa.local import install

APP = names.APP
WINDOWS = sys.platform == "win32"
# The variables Codex gives a stdio server besides the entry's env
# (codex-rs/rmcp-client/src/utils.rs, protocol/src/shell_environment.rs @ 582e5f8).
CODEX_SERVER_ENV = (
    ["PATH", "PATHEXT", "SHELL", "COMSPEC", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "USERNAME",
     "USERDOMAIN", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "PROGRAMFILES", "PROGRAMFILES(X86)",
     "PROGRAMW6432", "PROGRAMDATA", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP", "TMPDIR",
     "POWERSHELL", "PWSH"] if WINDOWS else
    ["HOME", "LOGNAME", "PATH", "SHELL", "USER", "__CF_USER_TEXT_ENCODING", "LANG", "LC_ALL",
     "TERM", "TMPDIR", "TZ"])
RULE = "Answer install questions in plain words."


def _installed_command() -> Path:
    path = Path(sys.executable).parent / (f"{APP}.exe" if WINDOWS else APP)
    assert path.is_file(), f"the {APP} console script isn't next to {sys.executable}"
    return path


@pytest.fixture
def machine(tmp_path):
    """A home whose path holds a space and a non-ASCII letter, the client folders in it,
    the installed command copied under such a path too, and the environments a terminal
    and a client would give."""
    root = tmp_path / "Zoë space"
    home = root / "home"
    for folder in (home / ".claude", home / ".codex", root / "work" / ".git"):
        folder.mkdir(parents=True)
    exe = root / "bin dir" / _installed_command().name
    exe.parent.mkdir()
    shutil.copy2(_installed_command(), exe)
    base = {k: v for k, v in os.environ.items()  # a user's terminal, not the suite's store
            if not k.startswith((names.ENV_PREFIX, "CLAUDE", "CODEX", "XDG_"))
            and k not in ("DATABASE_URL", "ENV_FILE")}
    terminal = dict(base, HOME=str(home), USERPROFILE=str(home), PYTHONIOENCODING="utf-8",
                    LOCALAPPDATA=str(home / "AppData" / "Local"),
                    APPDATA=str(home / "AppData" / "Roaming"))
    # what a client started elsewhere might give its processes: another default data
    # folder, and stores named in the environment (an application's, a dev shell's)
    other_store = "sqlite:///" + (root / "elsewhere" / "other.db").as_posix()
    other_settings = root / "other.env"  # a server's settings file, naming yet another store
    other_settings.write_text("DATABASE_URL=sqlite:///"
                              + (root / "elsewhere" / "third.db").as_posix() + "\n",
                              encoding="utf-8")
    elsewhere = dict(terminal, LOCALAPPDATA=str(root / "elsewhere"),
                     XDG_DATA_HOME=str(root / "elsewhere"), DATABASE_URL=other_store,
                     ENV_FILE=str(other_settings), **{names.PROJECT_ENV: "intruder"})
    (home / ".claude.json").write_text(json.dumps({"numStartups": 1}, indent=2) + "\n",
                                       encoding="utf-8")
    return {"root": root, "home": home, "work": root / "work", "exe": exe,
            "terminal": terminal, "elsewhere": elsewhere}


def _run(m, *args, env=None):
    return subprocess.run([str(m["exe"]), *args], cwd=m["work"], env=env or m["terminal"],
                          capture_output=True, text=True, encoding="utf-8", timeout=120)


def _event(m, source="startup"):
    return json.dumps({"session_id": "s", "hook_event_name": "SessionStart", "source": source,
                       "cwd": str(m["work"])}).encode()


def _codex_shell(command: str) -> list[str]:
    """How Codex runs a hook's command (codex-rs core/src/shell.rs): PowerShell
    -NoProfile -Command with its exit-code lines on Windows, the user's shell -c else."""
    if WINDOWS:
        return ["powershell.exe", "-NoProfile", "-Command",
                command + "\nif ($?) { exit 0 }\nif ($LASTEXITCODE) { exit $LASTEXITCODE }"
                          "\nexit 1"]
    return [os.environ.get("SHELL") or "/bin/sh", "-c", command]


def _remember_through_the_server(m, entry: dict) -> str:
    env = {k: m["elsewhere"][k] for k in CODEX_SERVER_ENV if k in m["elsewhere"]}
    env.update(entry.get("env") or {})
    params = StdioServerParameters(command=entry["command"], args=entry["args"],
                                   cwd=str(m["work"]), env=env)

    async def go():
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                res = await s.call_tool("remember", {
                    "type": "preference", "content": RULE, "metadata": {"topic": "wording"},
                    "body": "The user said so while installing.", "origin": "user"})
                assert not res.is_error, res.content[0].text
                return res.content[0].text

    return anyio.run(go)


def test_every_written_command_uses_one_store_and_project(machine):
    m = machine
    for client in install.CLIENTS:
        done = _run(m, "install", client, "--yes")
        assert done.returncode == 0, done.stderr
        assert "done" in done.stdout
        assert _run(m, "install", client, "--check").returncode == 0
    bound = _run(m, "bind", "install-proof")
    assert bound.returncode == 0, bound.stderr

    home = m["home"]
    codex_toml = (home / ".codex" / "config.toml").read_text(encoding="utf-8")
    codex_server = tomllib.loads(codex_toml)["mcp_servers"][APP]
    assert codex_server["command"] == str(m["exe"])
    said = _remember_through_the_server(m, codex_server)
    assert said.startswith("stored #1"), said

    claude_hook = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))[
        "hooks"]["SessionStart"][0]["hooks"][0]
    exec_form = subprocess.run([claude_hook["command"], *claude_hook["args"]], cwd=m["work"],
                               env=m["elsewhere"], input=_event(m), capture_output=True,
                               timeout=60)
    codex_command = json.loads((home / ".codex" / "hooks.json").read_text(encoding="utf-8"))[
        "hooks"]["SessionStart"][0]["hooks"][0]["command"]
    if WINDOWS:  # the copied command's folder has a space: PowerShell's call operator
        assert codex_command.startswith("& '")
    shell = subprocess.run(_codex_shell(codex_command), cwd=m["work"], env=m["elsewhere"],
                           input=_event(m, "compact"), capture_output=True, timeout=60)
    for ran in (exec_form, shell):
        out = ran.stdout.decode("utf-8")
        assert ran.returncode == 0, ran.stderr.decode("utf-8", "replace")
        assert out.startswith(f"Memory ({APP}) for project install-proof"), out[:300]
        assert RULE in out

    listed = _run(m, "list", "--kind", "rule")
    assert RULE in listed.stdout, listed.stdout + listed.stderr
    assert not (m["root"] / "elsewhere").exists()  # nothing resolved the other folder

    # taking it out leaves the files as they were, the ones it made empty (the memory
    # stays)
    before = (home / ".claude.json").read_text(encoding="utf-8")
    for client in install.CLIENTS:
        gone = _run(m, "install", client, "--remove", "--yes")
        assert gone.returncode == 0, gone.stderr
    assert json.loads((home / ".claude.json").read_text(encoding="utf-8")) == {"numStartups": 1}
    assert json.loads(before)["mcpServers"]  # it was there before the removal
    for made in (home / ".claude" / "settings.json", home / ".codex" / "hooks.json"):
        assert json.loads(made.read_text(encoding="utf-8")) == {}, made
    assert (home / ".codex" / "config.toml").read_text(encoding="utf-8") == ""
    assert _run(m, "list", "--kind", "rule").stdout.count(RULE) == 1
    check = _run(m, "install", "codex", "--check")
    assert check.returncode == 1 and f"not installed ({APP} install codex" in check.stdout


def test_without_a_terminal_or_yes_nothing_is_written(machine):
    m = machine
    before = (m["home"] / ".claude.json").read_bytes()
    # a pipe (an agent's tool), and the null device (a console device on Windows, which
    # never answers the question)
    for stdin in (subprocess.PIPE, subprocess.DEVNULL):
        asked = subprocess.run([str(m["exe"]), "install", "claude-code"], cwd=m["work"],
                               env=m["terminal"], capture_output=True, text=True,
                               encoding="utf-8", stdin=stdin, timeout=60)
        assert asked.returncode == 1
        assert "nothing was written: run again with --yes" in asked.stderr, asked.stderr
        assert f"memory server {APP} (user scope): added" in asked.stdout  # the plan shown
    assert (m["home"] / ".claude.json").read_bytes() == before
    assert not (m["home"] / ".claude" / "settings.json").exists()
    dry = _run(m, "install", "codex", "--dry-run")
    assert dry.returncode == 0 and "dry run: nothing was written" in dry.stdout
    assert not (m["home"] / ".codex" / "config.toml").exists()
    check = _run(m, "install", "codex", "--check")
    assert check.returncode == 1 and "fail" in check.stdout


def test_two_installs_at_once_leave_one_server_and_one_hook(machine):
    m = machine
    runs = [subprocess.Popen([str(m["exe"]), "install", "codex", "--yes"], cwd=m["work"],
                             env=m["terminal"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            for _ in range(3)]
    for p in runs:
        out, err = p.communicate(timeout=120)
        assert p.returncode == 0, err.decode("utf-8", "replace")
    config = (m["home"] / ".codex" / "config.toml").read_text(encoding="utf-8")
    assert config.count(f"[mcp_servers.{APP}]") == 1
    hooks = json.loads((m["home"] / ".codex" / "hooks.json").read_text(encoding="utf-8"))
    assert len(hooks["hooks"]["SessionStart"]) == 1


def test_installs_at_once_from_terminals_with_other_data_folders_all_land(machine):
    """One install per client's files at a time, whatever data folder each terminal
    resolves (a lock in the data folder let these overwrite each other)."""
    m = machine
    runs = [subprocess.Popen([str(m["exe"]), "install", "claude-code", "--yes", "--name",
                              f"s{i}"], cwd=m["work"],
                             env=dict(m["terminal"],
                                      **{names.DATA_DIR_ENV: str(m["root"] / f"d{i}")}),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            for i in range(6)]
    for p in runs:
        out, err = p.communicate(timeout=180)
        assert p.returncode == 0, err.decode("utf-8", "replace")
    servers = json.loads((m["home"] / ".claude.json").read_text(encoding="utf-8"))["mcpServers"]
    assert sorted(servers) == [f"s{i}" for i in range(6)]
    groups = json.loads((m["home"] / ".claude" / "settings.json").read_text(
        encoding="utf-8"))["hooks"]["SessionStart"]
    assert sorted(g["hooks"][0]["args"][-1] for g in groups) == [f"s{i}" for i in range(6)]


def test_a_terminal_whose_environment_names_a_store_is_told_how_to_fix_it(machine):
    m = machine
    refused = _run(m, "install", "codex", "--yes",
                   env=dict(m["terminal"], DATABASE_URL="postgresql://app@db/app"))
    assert refused.returncode == 1
    said = " ".join(refused.stderr.split())
    assert "this terminal uses the store postgres at db" in said
    assert "add the line DATABASE_URL=sqlite:///" in said
    assert not (m["home"] / ".codex" / "config.toml").exists()


def test_a_file_a_client_rewrites_meanwhile_is_planned_again(machine, monkeypatch):
    """A running client may rewrite its file between install's read and its write:
    install plans again from what the file holds then, keeping the client's change."""
    m = machine
    state = m["home"] / ".claude.json"
    real_plan = install.plan
    calls = []

    def plan_then_the_client_writes(*args, **kwargs):
        changes = real_plan(*args, **kwargs)
        if not calls:
            state.write_text(json.dumps({"numStartups": 2, "tipsShown": 5}), encoding="utf-8")
        calls.append(1)
        return changes

    monkeypatch.setattr(install, "plan", plan_then_the_client_writes)
    t = install.Target(str(m["exe"]), str(m["root"] / "data"), "test", None, APP)
    install.apply("claude-code", t, env=m["terminal"], home=m["home"])
    assert len(calls) == 2
    doc = json.loads(state.read_text(encoding="utf-8"))
    assert doc["numStartups"] == 2 and doc["tipsShown"] == 5 and APP in doc["mcpServers"]


def test_a_hook_given_its_data_folder_uses_it_whatever_its_environment_says(machine, tmp_path):
    m = machine
    # a name Click would rewrite on Windows ($VARS, wildcards), passed through as written
    data = tmp_path / "pinned $HOME [x] data"
    (tmp_path / "pinned $HOME x data").mkdir()  # what the wildcard would have matched
    pinned = dict(m["terminal"], **{names.DATA_DIR_ENV: str(data)})
    assert _run(m, "bind", "pinned-proof", env=pinned).returncode == 0
    ran = subprocess.run([str(m["exe"]), "hook", "session-start", "--data-dir", str(data)],
                         cwd=m["work"], env=m["elsewhere"], input=_event(m),
                         capture_output=True, timeout=60)
    out = ran.stdout.decode("utf-8")
    assert ran.returncode == 0 and out.startswith(f"Memory ({APP}) for project pinned-proof"), out
    project = subprocess.run([str(m["exe"]), "hook", "session-start", "--data-dir", str(data),
                              "--project", "nowhere"], cwd=m["work"], env=m["elsewhere"],
                             input=_event(m), capture_output=True, timeout=60)
    assert "nowhere" in project.stdout.decode("utf-8")  # --project pins one for every folder
    named = subprocess.run([str(m["exe"]), "hook", "session-start", "--data-dir", str(data),
                            "--server", "local-memory"], cwd=m["work"], env=m["elsewhere"],
                           input=_event(m), capture_output=True, timeout=60)
    assert named.stdout.decode("utf-8").startswith(
        f"Memory ({APP}, through the MCP server named local-memory) for project pinned-proof")
    assert not (m["root"] / "elsewhere").exists()
