"""``install``'s edits of the clients' files: what it writes, what it leaves alone, and
what it refuses, on real files in a throwaway home (no client runs here; the real
processes are in tests/integration/test_install.py)."""

import json
import os
import re
import stat
import sys
import tomllib
from pathlib import Path

import pytest

from mayinsa import names
from mayinsa.local import install
from mayinsa.local.install import InstallError, Target

APP = names.APP


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    (h / ".claude").mkdir(parents=True)
    (h / ".codex").mkdir()
    return h


@pytest.fixture
def exe(tmp_path):
    path = tmp_path / "bin" / f"{APP}.exe"
    path.parent.mkdir()
    path.write_bytes(b"")
    return str(path)


def _t(exe, data="/data/x", project=None, name=APP):
    return Target(exe, data, "test", project, name)


def _apply(client, t, home, *, remove=False, env=None, platform="linux"):
    changes = install.plan(client, t, remove=remove, env=env or {}, home=home,
                           platform=platform)
    install._write_all(changes)
    return changes


def _json(path: Path):
    return json.loads(path.read_text(encoding="utf-8").lstrip("\ufeff"))


def _groups(path: Path):
    return _json(path)["hooks"]["SessionStart"]


def _ours_args(data="/data/x", project=None, server=None, head=("hook", "session-start")):
    out = [*head, "--data-dir", data]
    if project:
        out += ["--project", project]
    if server:
        out += ["--server", server]
    return out


OTHER_GROUP = {"matcher": "startup", "hooks": [{"type": "command", "command": "other-tool go"}]}


# --------------------------------------------------------------------------- Claude Code


def test_claude_code_gets_its_server_and_hook_and_keeps_everything_else(home, exe):
    state = home / ".claude.json"
    state.write_text(json.dumps({"numStartups": 3, "mcpServers": {
        "other": {"type": "http", "url": "https://x.example/mcp",
                  "headers": {"Authorization": "Bearer secret"}}}, "zeta": [1, 2]}, indent=2))
    t = _t(exe, project="acme")
    changes = _apply("claude-code", t, home)
    doc = _json(state)
    assert list(doc) == ["numStartups", "mcpServers", "zeta"]  # the file's order kept
    assert doc["mcpServers"]["other"]["headers"] == {"Authorization": "Bearer secret"}
    assert doc["mcpServers"][APP] == {
        "type": "stdio", "command": exe, "args": _ours_args(project="acme", head=("mcp",))}
    assert _groups(home / ".claude" / "settings.json") == [{
        "matcher": "startup|clear|compact", "hooks": [{
            "type": "command", "command": exe, "args": _ours_args(project="acme"),
            "timeout": 30}]}]
    # what the plan prints shows our entries, never another server's token
    assert "secret" not in install.describe("claude-code", t, changes, remove=False)
    assert install.backup_path(state).is_file()
    # again: nothing to change
    assert not any(c.changed for c in install.plan("claude-code", t, env={}, home=home))


def test_claude_config_dir_moves_both_files(tmp_path, exe):
    configured = tmp_path / "cfg"
    configured.mkdir()
    _apply("claude-code", _t(exe), tmp_path / "nohome", env={"CLAUDE_CONFIG_DIR": str(configured)})
    assert APP in _json(configured / ".claude.json")["mcpServers"]
    assert _groups(configured / "settings.json")
    assert not (tmp_path / "nohome").exists()


def test_a_hook_goes_after_other_tools_and_stays_where_it_was_first_written(home, exe):
    settings = home / ".claude" / "settings.json"
    settings.write_text(json.dumps({"hooks": {"SessionStart": [OTHER_GROUP]}}))
    _apply("claude-code", _t(exe), home)
    later = {"matcher": "clear", "hooks": [{"type": "command", "command": "later-tool"}]}
    doc = _json(settings)
    doc["hooks"]["SessionStart"].append(later)  # another tool installs after us
    settings.write_text(json.dumps(doc))
    _apply("claude-code", _t(exe, data="/data/moved"), home)
    groups = _groups(settings)
    assert groups[0] == OTHER_GROUP and groups[2] == later
    assert groups[1]["hooks"][0]["args"] == _ours_args("/data/moved")  # replaced in place


def test_extra_copies_of_the_hook_go_and_a_shared_group_keeps_its_other_handler(home, exe):
    settings = home / ".claude" / "settings.json"
    ours = {"type": "command", "command": f"/old/{APP}", "args": ["hook", "session-start"]}
    shared = {"matcher": "startup|resume", "hooks": [ours, {"type": "command", "command": "x"}]}
    alone = {"matcher": "compact", "hooks": [dict(ours)]}
    settings.write_text(json.dumps({"hooks": {"SessionStart": [shared, OTHER_GROUP, alone]}}))
    _apply("claude-code", _t(exe), home)
    groups = _groups(settings)
    assert groups[0] == {"matcher": "startup|resume",
                         "hooks": [{"type": "command", "command": "x"}]}
    assert groups[1] == OTHER_GROUP
    assert len(groups) == 3 and groups[2]["matcher"] == "startup|clear|compact"
    assert [h["command"] for g in groups for h in g["hooks"]].count(exe) == 1


@pytest.mark.parametrize("client", ["claude-code", "codex"])
def test_a_command_that_only_mentions_ours_is_not_ours(home, exe, client):
    """A user's compound command, or one that prints the words, runs our hook among
    other things or not at all: install neither rewrites nor removes it."""
    theirs = [
        {"type": "command", "command": f"my-sync pull && {APP} hook session-start --project "
                                       "acme; notify-send ready"},
        {"type": "command", "command": f"echo 'tip: {APP} hook session-start loads rules'"},
        {"type": "command", "command": f"{APP} hook session-start --verbose"},
        {"type": "command", "command": f"{APP} hook session-start --verbose yes"},
        # our own options, with a value a shell reads as more than one command
        {"type": "command", "command": f"{APP} hook session-start --data-dir /d;reboot"},
        {"type": "command", "command": f"{APP} hook session-start --data-dir $(id)"},
        {"type": "command", "command": f"/opt/{APP}", "args": ["hook", "session-start", "x"]}]
    path = home / (".claude/settings.json" if client == "claude-code" else ".codex/hooks.json")
    path.write_text(json.dumps({"hooks": {"SessionStart": [{"matcher": "startup",
                                                             "hooks": theirs}]}}))
    _apply(client, _t(exe), home)
    groups = _groups(path)
    assert groups[0] == {"matcher": "startup", "hooks": theirs}
    assert len(groups) == 2
    _apply(client, _t(exe), home, remove=True)
    assert _groups(path) == [{"matcher": "startup", "hooks": theirs}]


def test_a_rerun_keeps_what_the_user_added_to_our_entries(home, exe):
    """An env, a timeout, a status message added by hand stay; only the command and its
    arguments are install's, and the plan never prints what the user added (a token)."""
    _apply("claude-code", _t(exe), home)
    _apply("codex", _t(exe), home)
    state = home / ".claude.json"
    doc = _json(state)
    doc["mcpServers"][APP]["env"] = {"HTTPS_PROXY": "http://user:s3cret@proxy:8080"}
    doc["mcpServers"][APP]["timeout"] = 5
    state.write_text(json.dumps(doc))
    settings = home / ".claude" / "settings.json"
    hooks = _json(settings)
    hooks["hooks"]["SessionStart"][0]["hooks"][0]["statusMessage"] = "Loading memory"
    settings.write_text(json.dumps(hooks))
    config = home / ".codex" / "config.toml"
    config.write_text(config.read_text() + "startup_timeout_sec = 20\n"
                      "enabled_tools = ['context', 'list']\n"
                      f"[mcp_servers.{APP}.env]\nHTTPS_PROXY = 'x'\n")
    shown = install.describe("claude-code", _t(exe, data="/data/new"), install.plan(
        "claude-code", _t(exe, data="/data/new"), env={}, home=home), remove=False)
    assert "s3cret" not in shown and "kept as they are: env, timeout" in shown
    _apply("claude-code", _t(exe, data="/data/new"), home)
    _apply("codex", _t(exe, data="/data/new"), home)
    server = _json(state)["mcpServers"][APP]
    assert server["env"] == {"HTTPS_PROXY": "http://user:s3cret@proxy:8080"}
    assert server["timeout"] == 5 and server["args"] == _ours_args("/data/new", head=("mcp",))
    handler = _groups(settings)[0]["hooks"][0]
    assert handler["statusMessage"] == "Loading memory"
    assert handler["args"] == _ours_args("/data/new")
    table = tomllib.loads(config.read_text())["mcp_servers"][APP]
    assert table == {"command": exe, "args": _ours_args("/data/new", head=("mcp",)),
                     "startup_timeout_sec": 20, "enabled_tools": ["context", "list"],
                     "env": {"HTTPS_PROXY": "x"}}


def test_a_hand_written_windows_command_on_our_hook_goes_with_the_rest_of_the_command(
        home, exe):
    """Codex runs commandWindows instead of command on Windows: kept, it would keep
    running the old command after install wrote the new one."""
    hooks = home / ".codex" / "hooks.json"
    hooks.write_text(json.dumps({"hooks": {"SessionStart": [{"matcher": "startup", "hooks": [{
        "type": "command", "command": f"{APP} hook session-start",
        "commandWindows": f"& 'C:\\old\\{APP}.exe' hook session-start",
        "statusMessage": "Loading"}]}]}}))
    _apply("codex", _t(exe), home, platform="win32")
    handler = _groups(hooks)[0]["hooks"][0]
    assert "commandWindows" not in handler and handler["statusMessage"] == "Loading"
    assert handler["command"] == f"{exe} hook session-start --data-dir /data/x"


def test_remove_takes_out_only_ours_and_never_deletes_a_file(home, exe):
    state = home / ".claude.json"
    state.write_text(json.dumps({"mcpServers": {"other": {"command": "o"}}}))
    settings = home / ".claude" / "settings.json"
    settings.write_text(json.dumps({"env": {"A": "1"}, "hooks": {
        "SessionStart": [OTHER_GROUP], "Stop": [OTHER_GROUP]}}))
    t = _t(exe)
    _apply("claude-code", t, home)
    _apply("claude-code", t, home, remove=True)
    assert _json(state) == {"mcpServers": {"other": {"command": "o"}}}
    assert _json(settings) == {"env": {"A": "1"}, "hooks": {
        "SessionStart": [OTHER_GROUP], "Stop": [OTHER_GROUP]}}
    # a file left with nothing in it stays (it may be the user's own empty file, or a
    # symlink into their dotfiles): both clients read an empty object as no settings
    settings.unlink()
    _apply("claude-code", t, home)
    _apply("claude-code", t, home, remove=True)
    assert _json(settings) == {} and install.backup_path(settings).is_file()


def test_a_server_under_our_name_that_isnt_ours_is_refused_and_another_name_works(home, exe):
    state = home / ".claude.json"
    hosted = {"type": "http", "url": "https://memory.example/mcp"}
    state.write_text(json.dumps({"mcpServers": {APP: hosted}}))
    before = state.read_bytes()
    with pytest.raises(InstallError, match=f"already has an MCP server named {APP} that this "
                                           "install didn't write .http: https://memory"):
        install.plan("claude-code", _t(exe), env={}, home=home)
    assert state.read_bytes() == before
    _apply("claude-code", _t(exe, name="local-memory"), home)
    servers = _json(state)["mcpServers"]
    assert servers[APP] == hosted and servers["local-memory"]["command"] == exe
    # the hook says which server reaches this memory
    assert _groups(home / ".claude" / "settings.json")[0]["hooks"][0]["args"] == _ours_args(
        server="local-memory")
    # removing under the name leaves the hosted server alone
    changes = _apply("claude-code", _t(exe, name="local-memory"), home, remove=True)
    assert _json(state)["mcpServers"] == {APP: hosted}
    assert any("local-memory (user scope): removed" in s for s in changes[0].said)


def test_installs_under_two_names_keep_their_own_hooks(home, exe):
    _apply("claude-code", _t(exe), home)
    _apply("claude-code", _t(exe, name="second"), home)
    settings = home / ".claude" / "settings.json"
    assert len(_groups(settings)) == 2
    _apply("claude-code", _t(exe, name="second"), home, remove=True)
    assert [g["hooks"][0]["args"] for g in _groups(settings)] == [_ours_args()]
    assert [s for s, _ in _statuses("claude-code", _t(exe), home)] == ["ok", "ok"]
    # unnamed, --check and --remove take every server of this install's
    _apply("claude-code", _t(exe, name="third"), home)
    unnamed = _t(exe, name=None)
    assert sum(s == "ok" for s, _ in _statuses("claude-code", unnamed, home)) == 4
    _apply("claude-code", unnamed, home, remove=True)
    assert _json(home / ".claude" / "settings.json") == {}
    assert _json(home / ".claude.json") == {}  # it held only this install's servers


@pytest.mark.parametrize("text, why", [
    ('{"mcpServers": {', "isn't valid JSON"),
    ("[1, 2]", "doesn't hold a JSON object"),
    ('{"mcpServers": []}', '"mcpServers" that isn\'t an object'),
    ('{"cost": 1e999}', "has no value install can write back"),
    ('{"cost": NaN}', "NaN isn't JSON"),
])
def test_a_claude_file_install_cant_rewrite_exactly_is_refused_and_left_as_it_is(home, exe,
                                                                                 text, why):
    state = home / ".claude.json"
    state.write_text(text)
    with pytest.raises(InstallError, match=why):
        install.plan("claude-code", _t(exe), env={}, home=home)
    assert state.read_text() == text
    assert not (home / ".claude" / "settings.json").exists()


def test_settings_hooks_in_an_unknown_shape_are_refused(home, exe):
    settings = home / ".claude" / "settings.json"
    settings.write_text('{"hooks": {"SessionStart": {"matcher": "x"}}}')
    with pytest.raises(InstallError, match="SessionStart"):
        install.plan("claude-code", _t(exe), env={}, home=home)


def test_the_files_own_form_is_kept(home, exe):
    """A BOM, CRLF, a four-space or tab indent, a file on one line, and a lone surrogate
    (half an emoji, as a client can store it) all come back as they were."""
    settings = home / ".claude" / "settings.json"
    settings.write_bytes('\ufeff{\r\n    "theme": "dark"\r\n}\r\n'.encode())
    state = home / ".claude.json"
    state.write_text('{"history":["half \\ud83d","x"]}', encoding="utf-8")
    _apply("claude-code", _t(exe), home)
    raw = settings.read_bytes()
    assert raw.startswith("\ufeff".encode()) and b"\r\n" in raw
    assert b"\n" not in raw.replace(b"\r\n", b"")
    assert b'\r\n    "theme": "dark"' in raw  # four spaces, as it was
    text = state.read_text(encoding="utf-8")
    assert "\n" not in text.rstrip("\n") and '"half \\ud83d"' in text  # one line, escaped
    assert _json(state)["history"] == ["half \ud83d", "x"]
    tabbed = home / ".codex" / "hooks.json"
    tabbed.write_text('{\n\t"description": "mine"\n}\n')
    _apply("codex", _t(exe), home)
    assert '\n\t"description": "mine"' in tabbed.read_text()


def test_a_client_that_isnt_installed_is_refused(tmp_path, exe):
    home = tmp_path / "empty"
    home.mkdir()
    with pytest.raises(InstallError, match="is Claude Code installed"):
        install.plan("claude-code", _t(exe), env={}, home=home)
    with pytest.raises(InstallError, match="is Codex installed"):
        install.plan("codex", _t(exe), env={}, home=home)
    assert not list(home.iterdir())


def _problem(exe, data, **env):
    return install.target(command=exe, env={names.DATA_DIR_ENV: str(data), **env}).store_problem


def test_a_terminal_is_judged_by_the_store_it_resolves(tmp_path, exe):
    """The terminal's store against what a process started with --data-dir resolves,
    both decided by the settings code: a dev shell's DATABASE_URL is refused with the
    one line that fixes every process, and once that line is in config.env the terminal
    agrees (a check on variable names refused that state and sent users in a circle)."""
    data = tmp_path / "data"
    data.mkdir()
    default = "sqlite:///" + (data / "memory.db").as_posix()
    problem = _problem(exe, data, DATABASE_URL="postgresql://app:pw@db/app")
    assert f"add the line DATABASE_URL={default} to {data / 'config.env'}" in problem
    assert "pw" not in problem
    (data / "config.env").write_text(f"DATABASE_URL={default}\n")
    assert _problem(exe, data, DATABASE_URL="postgresql://app:pw@db/app") is None
    # a team's store named in config.env: every process uses it, whatever a shell exports
    team = "sqlite:///" + (tmp_path / "team.db").as_posix()
    (data / "config.env").write_text(f"DATABASE_URL={team}\n")
    assert _problem(exe, data, DATABASE_URL="postgresql://app:pw@db/app") is None
    # a server's ENV_FILE in the shell moves no local client's settings
    assert _problem(exe, data, ENV_FILE=str(tmp_path / "other.env")) is None


def test_a_store_line_is_never_suggested_with_a_secret_in_it(tmp_path, exe):
    """The fix names only the data folder's own file (a path); the URL a shell or a
    settings file holds (and its password, masked or not) is never repeated."""
    data = tmp_path / "data"
    data.mkdir()
    problem = _problem(exe, data, DATABASE_URL=(
        "postgresql://mem:S3cretPW@db:5999/memdb?password=QuerySecret9"))
    assert "add the line DATABASE_URL=sqlite:///" in problem
    for secret in ("S3cretPW", "QuerySecret9", "***"):
        assert secret not in problem, secret


def test_a_store_no_process_can_open_is_said_in_words(tmp_path, exe):
    for url in ("sqlite:///:memory:", "sqlite:///", "sqlite:///file:x.db"):
        problem = _problem(exe, tmp_path, DATABASE_URL=url)
        assert problem.startswith("this terminal's settings can't be used") and \
            "names no database file" in problem, (url, problem)


def test_a_bad_project_doesnt_stop_check_or_remove(tmp_path, exe):
    loose = install.target(command=exe, env={names.DATA_DIR_ENV: str(tmp_path),
                                             names.PROJECT_ENV: "!!!"},
                           need_exe=False)
    assert loose.project is None


def test_every_reason_comes_at_once_and_each_is_said_once(home, exe):
    state = home / ".claude.json"
    state.write_text(json.dumps({"mcpServers": {APP: {"type": "http", "url": "https://h/"}}}))
    (home / ".claude" / "settings.json").write_text(json.dumps({"env": {
        names.PROJECT_ENV: "zeta"}}))
    t = Target(exe, "/data/x", "test", None, APP, "this terminal uses the store X")
    with pytest.raises(InstallError) as said:
        install.plan("claude-code", t, env={}, home=home)
    text = str(said.value)
    assert "(1) this terminal uses the store X" in text
    assert "(2) " in text and "already has an MCP server" in text
    assert "(3) " in text and f"sets {names.PROJECT_ENV}=zeta" in text
    assert text.count("changed nothing") == 1


def test_a_store_problem_is_refused_with_every_other_reason_and_checked(home, exe, tmp_path):
    _apply("claude-code", _t(exe), home)
    t = Target(exe, "/data/x", "test", None, APP, "this terminal uses the store X")
    assert any(s == "fail" and "uses the store X" in text
               for s, text in _statuses("claude-code", t, home))
    state = home / ".claude.json"
    state.write_text(json.dumps({"mcpServers": {APP: {"type": "http", "url": "https://h/"}}}))
    with pytest.raises(InstallError) as said:  # both reasons in one answer
        install.plan("claude-code", t, env={}, home=home)
    assert "(1) this terminal uses the store X; and (2) " in str(said.value)
    assert "already has an MCP server named" in str(said.value)
    install.plan("claude-code", t, remove=True, env={}, home=home)  # removing is never held


def test_values_a_client_gives_the_memory_processes_are_never_dropped_silently(home, exe,
                                                                             tmp_path):
    """Claude Code's settings `env` (what earlier docs suggested; it reaches every command
    Claude Code runs) and the env of an entry not yet started with --data-dir chose the
    agents' folder, project and store; a disagreeing value is refused, and --check warns.
    Stores are compared as resolved, so an application's DATABASE_URL there is fixed by
    one config.env line, not by deleting it."""
    settings = home / ".claude" / "settings.json"
    data = tmp_path / "data"
    data.mkdir()
    old = tmp_path / "mem-old"
    settings.write_text(json.dumps({"env": {names.DATA_DIR_ENV: str(old), "OTHER": "1"}}))
    with pytest.raises(InstallError, match=f"sets {names.DATA_DIR_ENV}={re.escape(str(old))}, "
                                           "so what the client starts with it uses that "
                                           "folder"):
        install.plan("claude-code", _t(exe, data=str(data)), env={}, home=home)
    _apply("claude-code", _t(exe, data=str(old)), home)  # the same folder: fine
    # an application's DATABASE_URL in the client's env: one line in config.env answers it
    settings.write_text(json.dumps({"env": {"DATABASE_URL": "postgresql://app:pw@db/app"}}))
    with pytest.raises(InstallError) as said:
        install.plan("claude-code", _t(exe, data=str(data)), env={}, home=home)
    line = "DATABASE_URL=sqlite:///" + (data / "memory.db").as_posix()
    assert f"add the line {line} to {data / 'config.env'}" in str(said.value)
    assert "pw" not in str(said.value).replace("postgres", "")
    assert any(s == "warn" and "DATABASE_URL" in text for s, text in _statuses(
        "claude-code", _t(exe, data=str(data)), home))
    (data / "config.env").write_text(line + "\n")
    install.plan("claude-code", _t(exe, data=str(data)), env={}, home=home)  # agrees now
    # an entry already started with --data-dir: its env no longer decides anything
    config = home / ".codex" / "config.toml"
    _apply("codex", _t(exe), home)
    config.write_text(config.read_text() + f"env = {{ {names.PROJECT_ENV} = 'gamma' }}\n")
    install.plan("codex", _t(exe), env={}, home=home)
    # ... while one written by hand, without it, does
    config.write_text(f"[mcp_servers.{APP}]\ncommand = '{exe}'\nargs = ['mcp']\n"
                      f"env = {{ {names.PROJECT_ENV} = 'gamma' }}\n")
    with pytest.raises(InstallError, match=f"sets {names.PROJECT_ENV}=gamma, so what the "
                                           "client"):
        install.plan("codex", _t(exe), env={}, home=home)


def test_nothing_is_written_when_any_file_cant_be_written(home, exe):
    settings = home / ".claude" / "settings.json"
    settings.write_text("{}")
    os.chmod(settings, stat.S_IREAD)
    state = home / ".claude.json"
    state.write_text('{"numStartups": 1}')
    try:
        changes = install.plan("claude-code", _t(exe), env={}, home=home)
        with pytest.raises(InstallError, match="is read-only; .* changed nothing"):
            install._write_all(changes)
        assert state.read_text() == '{"numStartups": 1}'  # the other file untouched
        assert not install.backup_path(state).exists()
        assert not [p for p in home.rglob("*.tmp")]
    finally:
        os.chmod(settings, stat.S_IREAD | stat.S_IWRITE)


def test_a_read_only_copy_from_before_never_blocks_the_next_install(home, exe):
    state = home / ".claude.json"
    state.write_text("{}")
    saved = install.backup_path(state)
    saved.write_text("old")
    os.chmod(saved, stat.S_IREAD)
    _apply("claude-code", _t(exe), home)
    assert saved.read_text() == "{}"  # the state before this install


def test_copies_and_new_files_are_readable_by_their_owner_only(home, exe):
    state = home / ".claude.json"
    state.write_text('{"oauthAccount": {"token": "t"}}')
    _apply("claude-code", _t(exe), home)
    saved = install.backup_path(state)
    assert saved.read_text() == '{"oauthAccount": {"token": "t"}}'
    if sys.platform != "win32":  # Windows has no group/other mode bits to check
        assert stat.S_IMODE(saved.stat().st_mode) & 0o077 == 0
        assert stat.S_IMODE((home / ".claude" / "settings.json").stat().st_mode) & 0o077 == 0


def test_a_symlinked_settings_file_stays_a_symlink_and_its_copy_sits_by_the_target(home, exe,
                                                                                   tmp_path):
    real = tmp_path / "dotfiles" / "settings.json"
    real.parent.mkdir()
    real.write_text("{}")
    link = home / ".claude" / "settings.json"
    try:
        link.symlink_to(real)
    except OSError:  # Windows without the symlink privilege: a plain file shows the rest
        link.write_text("{}")
        _apply("claude-code", _t(exe), home)
        assert str(install.backup_path(link)) == str(link.resolve()) + install.BACKUP_SUFFIX
        return
    changes = _apply("claude-code", _t(exe), home)
    assert link.is_symlink() and _groups(real)
    assert str(install.backup_path(link)) == str(real) + install.BACKUP_SUFFIX
    assert str(real) + install.BACKUP_SUFFIX in install.next_steps(
        "claude-code", _t(exe), changes, remove=False, env={}, home=home)


def test_odd_files_are_refused_in_words_never_read_blindly(home, exe):
    (home / ".claude.json").mkdir()  # a folder where the file should be
    with pytest.raises(InstallError, match="isn't a regular file"):
        install.plan("claude-code", _t(exe), env={}, home=home)


# --------------------------------------------------------------------------- Codex

CONFIG = """# my codex config
model = "gpt-5"
notes = '''
[mcp_servers.{app}]
command = "not a table, a string"
'''
banner = \"\"\"a \\\"\"\" inside, then
[mcp_servers.{app}.env]
\"\"\"

[mcp_servers.other]
command = "other"  # trailing comment
""".replace("{app}", APP)


def test_codex_gets_a_table_appended_and_nothing_else_changes(home, exe):
    config = home / ".codex" / "config.toml"
    config.write_text(CONFIG, newline="\n")
    t = _t(exe, data="C:\\Users\\Zoë O'Neil\\data")  # a quote: a basic string then
    _apply("codex", t, home, platform="win32")
    text = config.read_text(encoding="utf-8")
    assert text.startswith(CONFIG)  # the strings that look like headers were left alone
    doc = tomllib.loads(text)
    assert doc["notes"] == tomllib.loads(CONFIG)["notes"]
    assert doc["mcp_servers"][APP] == {
        "command": exe, "args": _ours_args("C:\\Users\\Zoë O'Neil\\data", head=("mcp",))}
    assert f"command = '{exe}'" in text  # a Windows path in a literal string
    # one argument isn't a plain word: PowerShell's call operator, every argument quoted
    assert _groups(home / ".codex" / "hooks.json") == [{
        "matcher": "startup|clear|compact", "hooks": [{
            "type": "command", "timeout": 30,
            "command": f"& '{exe}' 'hook' 'session-start' '--data-dir' "
                       "'C:\\Users\\Zoë O''Neil\\data'"}]}]
    assert not any(c.changed for c in install.plan("codex", t, env={}, home=home,
                                                   platform="win32"))


@pytest.mark.parametrize("original", [
    CONFIG,
    CONFIG.replace("\n", "\r\n"),
    "model = 'x'",  # no final newline
    "[profiles.a]\nmodel = 'x'\n\n\n",
    "a = 1\n   \n",  # the user's own whitespace-only last line stays
    'model = "x"\n\n',  # and their own blank last line
    'model = "x"\r\n\r\n',
    "\ufeff# bom first\nmodel = 'x'\n",
])
def test_install_then_remove_gives_the_file_back(home, exe, original):
    config = home / ".codex" / "config.toml"
    config.write_bytes(original.encode())
    t = _t(exe)
    _apply("codex", t, home)
    assert tomllib.loads(config.read_text(encoding="utf-8").lstrip("\ufeff"))[
        "mcp_servers"][APP]["command"] == exe
    _apply("codex", t, home)  # again: nothing to change, the marker found
    assert config.read_text(encoding="utf-8").count("install codex") == 1
    _apply("codex", t, home, remove=True)
    expected = original if original.endswith("\n") else original + "\n"
    assert config.read_bytes().decode() == expected


def test_a_file_install_created_is_left_empty_by_remove_and_installs_again(home, exe):
    _apply("codex", _t(exe), home)
    _apply("codex", _t(exe), home, remove=True)
    assert (home / ".codex" / "config.toml").read_text() == ""
    assert _json(home / ".codex" / "hooks.json") == {}
    _apply("codex", _t(exe), home)
    assert [s for s, _ in _statuses("codex", _t(exe), home)] == ["ok", "ok"]


def test_a_hand_written_table_is_replaced_where_it_stands(home, exe):
    config = home / ".codex" / "config.toml"
    config.write_text(f"\ufeff[mcp_servers.{APP}]\ncommand = '/old/{APP}'\nargs = ['mcp']\n\n"
                      f"[mcp_servers.{APP}.env]\nUSER_X = '1'\n\n# about the next one\n"
                      "[profiles.a]\nmodel = 'x'\n", encoding="utf-8")
    _apply("codex", _t(exe), home)
    text = config.read_text(encoding="utf-8")
    assert text.startswith("\ufeff")
    assert text.index(f"[mcp_servers.{APP}]") < text.index("# about the next one")
    assert text.count(f"[mcp_servers.{APP}") == 1
    doc = tomllib.loads(text.lstrip("\ufeff"))
    assert doc["mcp_servers"][APP]["env"] == {"USER_X": "1"}  # the user's key kept
    assert doc["mcp_servers"][APP]["args"] == _ours_args(head=("mcp",))
    assert doc["profiles"] == {"a": {"model": "x"}}


def test_a_multiline_string_ending_on_a_comment_like_line_stays_in_its_table(home, exe):
    config = home / ".codex" / "config.toml"
    original = (f"[mcp_servers.{APP}]\ncommand = '/old/{APP}'\nargs = ['mcp']\n"
                "note = '''\nfirst\n# looks like a comment'''\n\n[profiles.a]\nmodel = 'x'\n")
    config.write_text(original)
    _apply("codex", _t(exe), home)
    text = config.read_text()
    doc = tomllib.loads(text)
    assert doc["mcp_servers"][APP]["note"] == "first\n# looks like a comment"
    assert doc["profiles"] == {"a": {"model": "x"}}
    assert text.count("looks like a comment") == 1  # no stray piece of the string left


@pytest.mark.parametrize("text", [
    f"mcp_servers.{APP}.command = '/x/{APP}'\nmcp_servers.{APP}.args = ['mcp']\n",
    f"[mcp_servers]\n{APP} = {{ command = '/x/{APP}', args = ['mcp'] }}\n",
])
def test_a_table_install_cant_edit_safely_is_refused(home, exe, text):
    config = home / ".codex" / "config.toml"
    config.write_text(text)
    with pytest.raises(InstallError, match="inline or with dotted keys"):
        install.plan("codex", _t(exe), env={}, home=home)
    assert config.read_text() == text


def test_an_edit_whose_result_doesnt_parse_back_as_intended_is_refused(home, exe):
    """The table is appended by line, then the whole file is parsed again: servers
    written as one inline table can't take another table, so nothing is written."""
    config = home / ".codex" / "config.toml"
    text = "mcp_servers = { other = { command = 'o' } }\n"
    config.write_text(text)
    with pytest.raises(InstallError, match="couldn't keep exactly"):
        install.plan("codex", _t(exe), env={}, home=home)
    assert config.read_text() == text


def test_malformed_codex_files_are_refused(home, exe):
    config = home / ".codex" / "config.toml"
    config.write_text("model = \n")
    with pytest.raises(InstallError, match="isn't valid TOML"):
        install.plan("codex", _t(exe), env={}, home=home)
    config.write_text("model = 'x'\n")
    (home / ".codex" / "hooks.json").write_text('{"hooks": {}, "mine": 1}')
    with pytest.raises(InstallError, match="keys Codex refuses there .mine"):
        install.plan("codex", _t(exe), env={}, home=home)


def test_a_codex_hook_already_in_config_toml_is_kept_or_refused(home, exe):
    config = home / ".codex" / "config.toml"
    t = _t(exe)
    command = install.shell_command(t.hook_argv(), windows=False)
    config.write_text("[[hooks.SessionStart]]\nmatcher = \"startup|clear|compact\"\n"
                      "[[hooks.SessionStart.hooks]]\ntype = \"command\"\n"
                      f"command = {install._toml_str(command)}\ntimeout = 30\n")
    changes = install.plan("codex", t, env={}, home=home, platform="linux")
    assert "already in" in changes[1].said[0] and not changes[1].changed
    assert not (home / ".codex" / "hooks.json").exists()
    config.write_text(f"[[hooks.SessionStart]]\nmatcher = \"startup\"\n"
                      f"[[hooks.SessionStart.hooks]]\ncommand = '{APP} hook session-start'\n")
    with pytest.raises(InstallError, match="Codex would run both"):
        install.plan("codex", t, env={}, home=home, platform="linux")
    config.write_text("[[hooks.SessionStart]]\nmatcher = 'x'\nhooks = 5\n")  # an odd shape
    assert install.plan("codex", t, env={}, home=home, platform="linux")[1].changed


def test_removing_a_codex_hook_says_when_another_tools_hook_moved(home, exe):
    hooks = home / ".codex" / "hooks.json"
    _apply("codex", _t(exe), home)
    doc = _json(hooks)
    doc["hooks"]["SessionStart"].append(OTHER_GROUP)
    hooks.write_text(json.dumps(doc))
    changes = _apply("codex", _t(exe), home, remove=True)
    assert any("may ask you to approve that one again" in s for s in changes[1].said)
    assert _groups(hooks) == [OTHER_GROUP]


def test_codex_home_moves_both_files(tmp_path, exe):
    codex_home = tmp_path / "ch"
    codex_home.mkdir()
    _apply("codex", _t(exe), tmp_path / "nohome", env={"CODEX_HOME": str(codex_home)})
    assert (codex_home / "config.toml").is_file() and (codex_home / "hooks.json").is_file()


# --------------------------------------------------------------------------- commands


@pytest.mark.parametrize("argv, windows, expected", [
    ([r"C:\Users\me\.local\bin\fg.exe", "hook", "session-start"], True,
     r"C:\Users\me\.local\bin\fg.exe hook session-start"),
    ([r"C:\Users\Alex Smith\bin\fg.exe", "hook", "--data-dir", r"C:\d"], True,
     r"& 'C:\Users\Alex Smith\bin\fg.exe' 'hook' '--data-dir' 'C:\d'"),
    ([r"C:\it's\fg.exe", "x\u2019y"], True, "& 'C:\\it''s\\fg.exe' 'x\u2019\u2019y'"),
    (["/home/me/bin/fg", "hook"], False, "/home/me/bin/fg hook"),
    (["/home/a b/fg", "it's"], False, "'/home/a b/fg' 'it'\"'\"'s'"),
    (["/x/fg", "=x", "a\\b'"], False, "'/x/fg' '=x' 'a'\"\\\\\"'b'\"'\"''"),
])
def test_a_codex_command_survives_its_shell(argv, windows, expected):
    command = install.shell_command(argv, windows=windows)
    assert command == expected
    assert install.command_words(command, windows=windows) == argv


def test_a_line_break_in_a_path_is_refused():
    with pytest.raises(InstallError, match="line break"):
        install.shell_command(["/a\nb/fg"], windows=False)


def test_a_pinned_project_is_written_as_the_slug_every_process_reads(tmp_path, exe):
    t = install.target(command=exe, env={names.DATA_DIR_ENV:str(tmp_path), names.PROJECT_ENV:'Acme "Web" App'})
    assert t.project == "acme-web-app"


def test_the_executable_is_the_running_command_with_its_exe(tmp_path):
    real = tmp_path / f"{APP}.exe"
    real.write_bytes(b"")
    assert install.executable(str(tmp_path / APP), platform="win32") == str(real)
    script = tmp_path / "cli.py"
    script.write_text("")
    with pytest.raises(InstallError, match="is a Python file"):
        install.executable(str(script), platform="linux")
    cached = tmp_path / "uv" / "cache" / "archive-v0" / "x" / f"{APP}.exe"
    cached.parent.mkdir(parents=True)
    cached.write_bytes(b"")
    with pytest.raises(InstallError, match="cache folder"):
        install.executable(str(cached), platform="win32")
    assert install.checked_executable(str(cached), platform="win32")  # --command: your call
    named_cache = tmp_path / "Users" / "cache" / ".local" / "bin" / f"{APP}.exe"
    named_cache.parent.mkdir(parents=True)
    named_cache.write_bytes(b"")
    assert install.executable(str(named_cache), platform="win32") == str(named_cache)
    shim = tmp_path / f"{APP}.cmd"
    shim.write_text("")
    with pytest.raises(InstallError, match="not an .exe"):
        install.checked_executable(str(shim), platform="win32")
    with pytest.raises(InstallError, match="is not a file"):
        install.checked_executable(str(tmp_path / "missing"), platform="linux")
    other = tmp_path / "python.exe"  # what argv[0] is when another program runs this code
    other.write_bytes(b"")
    with pytest.raises(InstallError, match=f"isn't named {APP}"):
        install.checked_executable(str(other), platform="win32")


def test_check_and_remove_need_no_installed_command_but_install_does(tmp_path):
    """Run from anything but the installed command (here: the test runner), install
    refuses; --check and --remove compare or take out the rest."""
    env = {names.DATA_DIR_ENV:str(tmp_path)}
    with pytest.raises(InstallError):
        install.target(env=env)
    unnamed = install.target(env=env, need_exe=False)
    assert unnamed.exe == "" and unnamed.data_dir == str(tmp_path)


def test_a_server_name_is_checked(tmp_path, exe):
    with pytest.raises(InstallError, match="can't name an MCP server"):
        install.target(command=exe, name="a b", env={names.DATA_DIR_ENV:str(tmp_path)})


# --------------------------------------------------------------------------- checks


def _statuses(client, t, home, env=None, platform="linux"):
    return [(c.status, c.text) for c in install.status(client, t, env=env or {}, home=home,
                                                       platform=platform)]


def test_check_says_ok_after_install_and_names_what_differs(home, exe):
    t = _t(exe)
    assert _statuses("claude-code", t, home) == [
        ("fail", f"not installed ({APP} install claude-code connects it)")]
    _apply("claude-code", t, home)
    _apply("codex", t, home)
    for client in ("claude-code", "codex"):
        assert [s for s, _ in _statuses(client, t, home)] == ["ok", "ok"]
        moved = _statuses(client, _t(exe, data="/data/new", project="p"), home)
        assert [s for s, _ in moved] == ["fail", "fail"]
        assert all("uses the data folder /data/x, this terminal uses /data/new" in text
                   and "pins project (none), this terminal pins p" in text for _, text in moved)


def test_check_reports_a_command_that_is_gone_and_hooks_turned_off(home, exe):
    t = _t(exe)
    _apply("claude-code", t, home)
    _apply("codex", t, home)
    settings = home / ".claude" / "settings.json"
    settings.write_text(json.dumps({**_json(settings), "disableAllHooks": True}))
    config = home / ".codex" / "config.toml"
    config.write_text(config.read_text() + "\n[features]\nhooks = false\n")
    Path(exe).unlink()
    for client in ("claude-code", "codex"):
        found = _statuses(client, t, home)
        assert sum("doesn't exist any more" in text for _, text in found) == 2, found
        assert any(s == "warn" and "off" in text for s, text in found), found


def test_check_warns_about_a_project_server_that_replaces_ours(home, exe):
    state = home / ".claude.json"
    state.write_text(json.dumps({"projects": {"/repo": {"mcpServers": {APP: {"command": "x"}}}}}))
    _apply("claude-code", _t(exe), home)
    assert any("replaces it there: /repo" in text for _, text in _statuses(
        "claude-code", _t(exe), home))


def test_check_never_crashes_on_odd_entries(home, exe):
    _apply("claude-code", _t(exe), home)
    state = home / ".claude.json"
    doc = _json(state)
    doc["mcpServers"][APP]["env"] = ["a"]
    doc["mcpServers"][APP]["args"] = ["mcp", "--data-dir"]  # an option without its value
    state.write_text(json.dumps(doc))
    found = _statuses("claude-code", _t(exe), home)
    assert ("warn", f"the server {APP} in {state} isn't this install's") in found


def test_doctor_reports_a_client_whose_pinned_folder_isnt_this_terminals(home, exe, tmp_path):
    _apply("claude-code", _t(exe, data=str(tmp_path / "old")), home)
    _apply("codex", _t(exe, data=str(tmp_path / "old"), name="named"), home)
    checks = install.installed_checks(env={names.DATA_DIR_ENV:str(tmp_path / "new")}, home=home)
    assert checks and all(c.status in ("warn", "ok") for c in checks)
    assert sum(c.status == "warn" and str(tmp_path / "old") in c.text for c in checks) == 4
    assert any("named" in c.text for c in checks)  # a server installed under --name too
    assert install.installed_checks(env={names.DATA_DIR_ENV:str(tmp_path / "x")},
                                    home=tmp_path / "empty") == []


def test_doctor_says_nothing_about_clients_where_there_is_no_home(monkeypatch, tmp_path):
    def no_home():
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(Path, "home", staticmethod(no_home))
    assert install.installed_checks(env={names.DATA_DIR_ENV:str(tmp_path)}) == []


def test_one_clients_unreadable_file_never_hides_the_others_checks(home, exe, tmp_path):
    _apply("claude-code", _t(exe, data=str(tmp_path / "d")), home)
    _apply("codex", _t(exe, data=str(tmp_path / "d")), home)
    (home / ".codex" / "config.toml").write_text("a = " + "[" * 3000 + "]" * 3000 + "\n")
    checks = install.installed_checks(env={names.DATA_DIR_ENV:str(tmp_path / "d")}, home=home)
    assert [c.status for c in checks if c.topic.startswith("claude-code")] == ["ok", "ok"]
    assert any(c.topic == "codex" and "isn't valid TOML" in c.text for c in checks)
    with pytest.raises(InstallError, match="isn't valid TOML"):
        install.plan("codex", _t(exe), env={}, home=home)


def test_a_write_that_fails_midway_puts_back_what_was_written(home, exe, monkeypatch):
    """A Windows ACL can refuse a replace the check before writing can't see: the file
    already written is put back, so a refusal changes nothing."""
    state = home / ".claude.json"
    state.write_text('{"numStartups": 1}')
    before = state.read_bytes()
    older = install.backup_path(state)
    older.write_text('{"older": "the copy from the last install that went through"}')
    real_replace = install._replace
    denied = Path(os.path.realpath(home / ".claude" / "settings.json"))

    def deny_settings(path, data, *, keep_mode):  # an ACL on that one file
        if Path(path) == denied:
            raise PermissionError(13, "Access is denied", str(path))
        real_replace(path, data, keep_mode=keep_mode)

    monkeypatch.setattr(install, "_replace", deny_settings)
    changes = install.plan("claude-code", _t(exe), env={}, home=home)
    with pytest.raises(InstallError, match="Access is denied; .* changed nothing \\(it put back"):
        install._write_all(changes)
    monkeypatch.setattr(install, "_replace", real_replace)
    assert state.read_bytes() == before
    assert not (home / ".claude" / "settings.json").exists()
    assert "the last install that went through" in older.read_text()  # copies untouched


def test_the_lock_sits_beside_the_clients_files_whatever_temp_says(home, monkeypatch, tmp_path):
    monkeypatch.setenv("TEMP", str(tmp_path / "t1"))
    monkeypatch.setenv("TMP", str(tmp_path / "t1"))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "t1"))
    assert install._lock_path("claude-code", {}, home) == home / ".claude" / f".{APP}-install.lock"
    assert install._lock_path("codex", {}, home) == home / ".codex" / f".{APP}-install.lock"


def test_odd_terminal_values_are_said_in_words(tmp_path, exe):
    with pytest.raises(InstallError, match=f"{names.PROJECT_ENV}='\\[\\{{' in this terminal "
                                           "can't name"):
        install.target(command=exe, env={names.DATA_DIR_ENV:str(tmp_path), names.PROJECT_ENV:"[{"})
    rooted = install.target(command=exe, env={names.DATA_DIR_ENV:os.sep + "x" + os.sep + "y"})
    assert rooted.data_dir == os.path.abspath(rooted.data_dir)  # a drive given on Windows
    if sys.platform == "win32":
        assert rooted.data_dir[1] == ":"
