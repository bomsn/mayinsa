"""``install``: connect an agent client on this machine to the local memory in one
command: the memory server (``mcp``) in the client's MCP configuration and the
session-start hook in its hooks, each started with the data folder every process must
share.

Every process that touches the memory must use one store, or an agent's writes land in
another store than the terminal's and nothing says so. The clients don't hand the
user's environment on alike: Codex gives a server only a fixed list of variables plus
the entry's ``env`` (and a hook whatever environment Codex itself started with), and
Claude Code can be set to do the same for servers. So install starts both processes
with ``--data-dir`` (and ``--project`` when this terminal pins one): a process started
that way takes its store from that folder alone (its memory.db, or ``config.env``
there), whatever store its environment happens to name. A terminal whose own
environment names a store is refused: its CLI would use that, the clients' processes
the folder. ``--check`` compares the entries with the terminal later, and doctor says
when they differ.

What it writes (plan §4 "P5.2 install, decided", from the clients' docs and source):
- Claude Code: the user-scope server (``mcpServers.<name>`` in ``~/.claude.json``) and a
  SessionStart group in ``~/.claude/settings.json``, exec form (``command`` + ``args``,
  no shell); both files under ``CLAUDE_CONFIG_DIR`` when it is set.
- Codex: ``[mcp_servers.<name>]`` in ``config.toml`` and a SessionStart group in
  ``hooks.json`` (``~/.codex``, or ``CODEX_HOME``). A Codex hook is a shell string, run
  by PowerShell on Windows and the user's shell elsewhere.

An entry is this install's when it starts the executable named ``names.APP`` with
exactly its own sub-command and options, nothing else: a user's command that merely
mentions it is theirs. It changes only those entries, keeps any key the user added to
them, leaves a hook where it first wrote it (Codex keys a hook's trust by its position
and a hash of it), never writes trust, refuses a file it can't parse or write before
writing any, keeps a private copy of each file it changes, replaces it whole, and never
prints the user's other entries (they can hold tokens).
"""

from __future__ import annotations

import json
import math
import os
import re
import shlex
import stat
import sys
import time
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from .. import names, oslock
from ..config import STORE_SETTINGS_ENV, SettingsError, local_store
from ..core.errors import InvalidInput
from ..core.taxonomy import slugify, slugify_agent, validate_niche_path
from ..store import sqlite_path
from . import paths
from .doctor import FAIL, OK, WARN, Check

CLIENTS = ("claude-code", "codex")
TITLES = {"claude-code": "Claude Code", "codex": "Codex"}
# Start, after /clear and after compaction; resume and fork continue a conversation
# that already holds the pack.
MATCHER = "startup|clear|compact"
# Seconds; the hook's own deadline is 5 s (local/hook.py), a client's default is 600.
HOOK_TIMEOUT = 30
HOOK_ARGS = ["hook", "session-start"]
SERVER_ARGS = ["mcp"]
DATA_DIR_OPTION = "--data-dir"
PROJECT_OPTION = "--project"
SERVER_OPTION = "--server"
AGENT_OPTION = "--agent"
NICHE_OPTION = "--niche"
_OPTIONS = (DATA_DIR_OPTION, PROJECT_OPTION, SERVER_OPTION, AGENT_OPTION, NICHE_OPTION)
# A hook handler's keys install writes; any other key a user added to ours stays (a
# hand-written commandWindows would otherwise override the command on Windows).
_OWNED_HOOK_KEYS = {"type", "command", "args", "commandWindows", "command_windows", "timeout"}
BACKUP_SUFFIX = f".{names.APP}-install.bak"
# Claude Code's rule for a server name, which Codex's admits too.
_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
# A byte-order mark: some Windows editors start a file with one, and it is kept.
_BOM = chr(0xFEFF)
# The four characters PowerShell takes as a single quote (doubled inside one).
_PS_QUOTES = "'" + "".join(map(chr, (0x2018, 0x2019, 0x201A, 0x201B)))
# Half of a UTF-16 pair, which a JSON string may hold escaped but UTF-8 can't encode.
_SURROGATE = re.compile(f"[{chr(0xD800)}-{chr(0xDFFF)}]")
# How often a file that changed under install is planned again before giving up.
_ATTEMPTS = 3


class InstallError(Exception):
    """Why install can't go on, in words; nothing has been written. ``short`` is the
    reason alone, for doctor (which changes nothing either way)."""

    def __init__(self, text: str, short: str | None = None) -> None:
        super().__init__(text)
        self.short = short or text


class _Moved(Exception):
    """A file changed between reading it and replacing it."""


@dataclass(frozen=True)
class Target:
    """What every process of a client must agree on. ``exe`` is empty when this
    process doesn't run from an installed command (doctor in a source checkout);
    ``name`` None means every server of this install's (``--check``/``--remove``);
    ``store_problem`` says why this terminal's commands would use another store than
    the processes install starts, when they would."""

    exe: str
    data_dir: str
    data_dir_source: str
    project: str | None
    name: str | None
    store_problem: str | None = None
    agent: str | None = None
    niche: str | None = None

    @property
    def server(self) -> str:
        return self.name or names.APP

    def _pins(self) -> list[str]:
        argv = [DATA_DIR_OPTION, self.data_dir]
        if self.project:
            argv += [PROJECT_OPTION, self.project]
        if self.agent:
            argv += [AGENT_OPTION, self.agent]
        if self.niche:
            argv += [NICHE_OPTION, self.niche]
        return argv

    def server_argv(self) -> list[str]:
        return [self.exe, *SERVER_ARGS, *self._pins()]

    def hook_argv(self) -> list[str]:
        argv = [self.exe, *HOOK_ARGS, *self._pins()]
        if self.server != names.APP:
            argv += [SERVER_OPTION, self.server]
        return argv


@dataclass
class Change:
    path: Path
    before: str | None  # the file as read; None when it doesn't exist
    after: str | None  # what it will hold; None: left as it is
    said: list[str] = field(default_factory=list)  # what changes, and our entries as written

    @property
    def changed(self) -> bool:
        return self.after is not None and self.after != self.before


# --------------------------------------------------------------------------- the target


def _ephemeral(path: Path) -> str | None:
    """The cache folder a one-off run lives in (uvx: ``uv/cache/archive-v0``; pipx run:
    ``.cache/pipx``, ``pipx/Cache``), or None."""
    parts = [p.lower() for p in path.parts]
    if "archive-v0" in parts:
        return "archive-v0"
    for i, part in enumerate(parts):
        if part in {"cache", ".cache", "caches"} and {
                parts[i - 1] if i else "", parts[i + 1] if i + 1 < len(parts) else ""
        } & {"uv", "pipx"}:
            return part
    return None


def executable(argv0: str | None = None, *, platform: str | None = None) -> str:
    """The command clients should start: the one running now. On Windows the console
    script's launcher strips ``.exe`` from ``argv[0]``; the real file is put back."""
    platform = sys.platform if platform is None else platform
    path = Path(os.path.abspath(sys.argv[0] if argv0 is None else argv0))
    if platform == "win32" and path.suffix.lower() != ".exe":
        exe = path.with_name(path.name + ".exe")
        if exe.is_file():
            path = exe
    found = checked_executable(str(path), platform=platform)
    cached = _ephemeral(Path(found))
    if cached:
        raise InstallError(f"{found} runs from a cache folder ({cached}), as a one-off run "
                           "(uvx, pipx run) does: it can be cleared, and then every session "
                           f"start would fail; install the tool (pipx install / uv tool "
                           f"install) and run install from it, or name a command with "
                           "--command")
    return found


def checked_executable(command: str, *, platform: str | None = None) -> str:
    platform = sys.platform if platform is None else platform
    path = Path(os.path.abspath(os.path.expanduser(command)))
    hint = (f"run install from the installed {names.APP} command (pipx install / uv tool "
            "install), or name it with --command")
    if not path.is_file():
        raise InstallError(f"{path} is not a file: clients couldn't start it; {hint}")
    if path.suffix.lower() == ".py":
        raise InstallError(f"{path} is a Python file, not the {names.APP} command; {hint}")
    if platform == "win32" and path.suffix.lower() != ".exe":
        raise InstallError(f"{path} is not an .exe: Claude Code starts a hook without a shell, "
                           f"which on Windows needs a real executable; {hint}")
    if _stem(str(path)) != names.APP:  # how --check, --remove and doctor know our entries
        raise InstallError(f"{path} isn't named {names.APP}; {hint}")
    return str(path)


def _terminal(env: Mapping[str, str],
              strict: bool = True) -> tuple[str, str, str | None, str | None]:
    """This terminal's data folder (whole: a Windows path without its drive would be
    another folder for a process started on another drive) and what named it, its
    pinned project (as the slug every process reads), and why its store isn't the one
    the processes install starts would use, if it isn't."""
    try:
        folder = paths.data_dir(env)
    except RuntimeError as e:  # no home folder
        raise InstallError(f"can't tell where the data folder is: {e}; set "
                           f"{names.DATA_DIR_ENV}") from e
    data = os.path.abspath(str(folder.path))
    raw = (env.get(names.PROJECT_ENV) or "").strip()
    try:
        project = slugify(raw) if raw else None
    except InvalidInput as e:
        if strict:  # --check and --remove compare or take out the rest
            raise InstallError(f"{names.PROJECT_ENV}={raw!r} in this terminal can't name a "
                               f"project ({e}); fix or unset it") from e
        project = None
    return data, folder.source, project, _store_problem(env, data)


def _store_label(url: str) -> str:
    path = sqlite_path(url)
    return str(path) if path is not None else paths.server_label(url)


def _same_path(a: str, b: str) -> bool:
    """One file or folder however spelled (relative, case, 8.3 short names, links)."""
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def _same_store(a: str, b: str) -> bool:
    pa, pb = sqlite_path(a), sqlite_path(b)
    if pa is not None and pb is not None:
        return _same_path(pa, pb)
    return a == b


def _pinned_env(env: Mapping[str, str], data_dir: str) -> dict[str, str]:
    """The environment a process started with ``--data-dir`` reads (cli._pinned)."""
    pinned = {k: v for k, v in env.items() if k not in STORE_SETTINGS_ENV}
    pinned[names.DATA_DIR_ENV] = data_dir
    return pinned


def _keep_memory_here(data_dir: str) -> str:
    """How to make every process use the data folder's own store: the exact line (a
    path: nothing secret). The data folder's config.env wins over the environment, so a
    DATABASE_URL a shell or client exports for an application stays that application's."""
    config_env = Path(data_dir) / names.CONFIG_FILE
    return (f"add the line DATABASE_URL={paths.database_url(Path(data_dir))} to "
            f"{config_env}: every process, this terminal included, then uses it (that file "
            "wins over the environment), and a DATABASE_URL elsewhere stays your "
            "application's")


def _store_problem(env: Mapping[str, str], data_dir: str) -> str | None:
    """Why this terminal's commands would use another store than a process started with
    ``--data-dir`` (which drops the store settings of its environment, cli._pinned), both
    decided by the settings code itself; None when they agree."""
    try:
        theirs, _ = local_store(_pinned_env(env, data_dir))
    except SettingsError as e:
        return f"the data folder's settings can't be used ({e})"
    try:
        mine, _ = local_store(env)
    except SettingsError as e:
        return f"this terminal's settings can't be used ({e})"
    if _same_store(mine, theirs):
        return None
    # Both read the same data folder, and its config.env wins over the environment, so
    # only this shell's DATABASE_URL (usually an application's) can set them apart.
    return (f"this terminal uses the store {_store_label(mine)}, but a client's processes, "
            f"which take theirs from the data folder only, would use {_store_label(theirs)}: "
            "to keep this machine's memory in the data folder, "
            f"{_keep_memory_here(data_dir)}; or unset DATABASE_URL in this terminal")


def target(*, command: str | None = None, name: str | None = None,
           agent: str | None = None, niche: str | None = None,
           env: Mapping[str, str] | None = None, need_exe: bool = True) -> Target:
    """What this terminal resolves: the executable, its data folder, its pinned project
    (if any), the server's name (None: unnamed), optional agent handle and default
    department (niche), and a store its environment names.
    ``--check`` and ``--remove`` don't need a usable executable (run from a one-off
    command, they compare or remove the rest); writing entries does."""
    env = os.environ if env is None else env
    try:
        exe = checked_executable(command) if command else executable()
    except InstallError:
        if need_exe:
            raise
        exe = ""
    if name is not None and not _NAME.fullmatch(name):
        raise InstallError(f"{name!r} can't name an MCP server: use letters, digits, - and _")
    agent_slug = None
    if agent is not None:
        try:
            agent_slug = slugify_agent(agent)
        except InvalidInput as e:
            raise InstallError(f"--agent {agent!r} is invalid: {e}") from e
    niche_path = None
    if niche is not None:
        try:
            niche_path = validate_niche_path(niche)
        except InvalidInput as e:
            raise InstallError(f"--niche {niche!r} is invalid: {e}") from e
    folder, source, project, problem = _terminal(env, strict=need_exe)
    return Target(exe, folder, source, project, name, problem, agent_slug, niche_path)


# --------------------------------------------------------------------------- files


def claude_files(env: Mapping[str, str], home: Path | None) -> tuple[Path, Path]:
    """(settings.json, .claude.json): ``CLAUDE_CONFIG_DIR`` moves both."""
    configured = env.get("CLAUDE_CONFIG_DIR")
    if configured:
        base = Path(configured).expanduser()
        return base / "settings.json", base / ".claude.json"
    if home is None:
        raise InstallError("no home folder to find Claude Code's settings in; set "
                           "CLAUDE_CONFIG_DIR")
    return home / ".claude" / "settings.json", home / ".claude.json"


def codex_files(env: Mapping[str, str], home: Path | None) -> tuple[Path, Path]:
    """(config.toml, hooks.json) in ``CODEX_HOME`` or ``~/.codex``."""
    configured = env.get("CODEX_HOME")
    if configured:
        base = Path(configured).expanduser()
    elif home is None:
        raise InstallError("no home folder to find Codex's settings in; set CODEX_HOME")
    else:
        base = home / ".codex"
    return base / "config.toml", base / "hooks.json"


def _win_retry(fn):
    """Retry brief Windows sharing violations (WinError 5/32) when another reader (e.g.
    doctor, a running client, or Defender) momentarily holds the file handle open."""
    for attempt in range(10):
        try:
            return fn()
        except PermissionError:
            if os.name != "nt" or attempt == 9:
                raise
            time.sleep(0.02 * (attempt + 1))
    raise AssertionError("unreachable")


def _read(path: Path) -> str | None:
    if path.exists() and not path.is_file():  # a FIFO would block, a folder can't be read
        raise InstallError(f"{path} isn't a regular file; {names.APP} changed nothing",
                           f"{path} isn't a regular file")
    try:
        data = _win_retry(path.read_bytes)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise InstallError(f"can't read {path}: {e.strerror or e}") from e
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as e:
        raise _refused(path, f"isn't UTF-8 text ({e.reason} at byte {e.start})") from e


def _newline(text: str | None) -> str:
    return "\r\n" if text and "\r\n" in text else "\n"


def _refused(path: Path, why: str) -> InstallError:
    return InstallError(f"{path} {why}; {names.APP} changed nothing. Fix or move the file, "
                        "then run install again", f"{path} {why}")


# --------------------------------------------------------------------------- JSON


def _finite(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):  # 1e999: JSON writes it back as Infinity, which isn't JSON
        raise ValueError(f"the number {text} has no value install can write back")
    return value


def _not_json(text: str) -> object:
    raise ValueError(f"{text} isn't JSON")


def _json_doc(path: Path, text: str | None) -> dict:
    if text is None or not text.lstrip(_BOM).strip():
        return {}
    try:
        data = json.loads(text.lstrip(_BOM), parse_float=_finite, parse_constant=_not_json)
    except (ValueError, RecursionError) as e:
        raise _refused(path, f"isn't valid JSON ({e})") from e
    if not isinstance(data, dict):
        raise _refused(path, "doesn't hold a JSON object")
    return data


def _indent(before: str | None) -> int | str | None:
    """The file's own indent (two spaces for a new one; None: written on one line)."""
    body = (before or "").lstrip(_BOM).strip()
    if not body:
        return 2
    if "\n" not in body:
        return None
    m = re.search(r"\n([ \t]+)\S", body)
    if not m:
        return 2
    return "\t" if m.group(1).startswith("\t") else len(m.group(1))


def _json_text(data: dict, before: str | None) -> str:
    """As the clients write it, in the file's own indent, line ends and byte-order mark;
    a lone surrogate (a client can store half an emoji) stays an escape."""
    indent = _indent(before)
    text = json.dumps(data, indent=indent, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":") if indent is None else None)
    text = _SURROGATE.sub(lambda m: f"\\u{ord(m.group()):04x}", text) + "\n"
    if _newline(before) == "\r\n":
        text = text.replace("\n", "\r\n")
    if before and before.startswith(_BOM):
        text = _BOM + text
    return text


def _stem(command: object) -> str:
    """The executable's name without folder or ``.exe``, from a path in either form."""
    if not isinstance(command, str) or not command.strip():
        return ""
    base = re.split(r"[\\/]", command.strip().strip("'\""))[-1]
    return base[:-4].lower() if base.lower().endswith(".exe") else base.lower()


def _options(words: list, head: list[str]) -> dict[str, str] | None:
    """The options of ``words`` when they run our executable with ``head`` and nothing
    but our own options after it; None for anything else (a command that merely
    mentions ours, a compound line, another program)."""
    if (len(words) < 1 + len(head) or not all(isinstance(w, str) for w in words)
            or _stem(words[0]) != names.APP or words[1:1 + len(head)] != head):
        return None
    rest = words[1 + len(head):]
    if len(rest) % 2:
        return None
    found: dict[str, str] = {}
    for flag, value in zip(rest[::2], rest[1::2], strict=True):
        if flag not in _OPTIONS or flag in found:
            return None
        found[flag] = value
    return found


def _server_options(entry: object) -> dict[str, str] | None:
    if not isinstance(entry, dict) or entry.get("type", "stdio") != "stdio":
        return None
    args = entry.get("args", [])
    return _options([entry.get("command"), *args], SERVER_ARGS) if isinstance(args, list) \
        else None


def _hook_options(handler: object) -> dict[str, str] | None:
    """Our hook's options, in Claude Code's exec form or as the command line a shell runs
    (as ``shell_command`` writes it, PowerShell's or POSIX quoting, or a person's)."""
    if not isinstance(handler, dict) or handler.get("type", "command") != "command":
        return None
    args = handler.get("args")
    if isinstance(args, list):
        return _options([handler.get("command"), *args], HOOK_ARGS)
    for key in ("command", "commandWindows", "command_windows"):
        command = handler.get(key)
        if isinstance(command, str):
            for windows in (True, False):
                words = command_words(command, windows=windows)
                found = _options(words, HOOK_ARGS)
                # exactly the line install writes for these words: anything a shell would
                # read as more (`;`, `&&`, `$(...)` inside a value) is a user's own line
                if found is not None and _written_as(words, windows) == command.strip():
                    return found
    return None


def _written_as(words: list[str], windows: bool) -> str | None:
    try:
        return shell_command(words, windows=windows)
    except InstallError:
        return None


def _ours_hook(handler: object, name: str | None) -> bool:
    found = _hook_options(handler)
    return found is not None and (name is None or found.get(SERVER_OPTION, names.APP) == name)


def _session_groups(doc: dict, path: Path, *, create: bool) -> list | None:
    hooks = doc.get("hooks")
    if hooks is None:
        if not create:
            return None
        hooks = doc["hooks"] = {}
    if not isinstance(hooks, dict):
        raise _refused(path, 'holds "hooks" that isn\'t an object')
    groups = hooks.get("SessionStart")
    if groups is None:
        if not create:
            return None
        groups = hooks["SessionStart"] = []
    if not isinstance(groups, list) or not all(
            isinstance(g, dict) and isinstance(g.get("hooks", []), list) for g in groups):
        raise _refused(path, 'holds "SessionStart" hooks in a shape it doesn\'t know')
    return groups


def _put_hook(doc: dict, path: Path, handler: dict, name: str) -> tuple[str, bool]:
    """Our handler among the SessionStart groups: where our first copy already is (a
    client's trust can be tied to the position), keeping any key the user added to it,
    else in a new group at the end; any further copy goes (Codex would run each).
    Returns ("added" | "updated" | "", whether another tool's hook moved)."""
    groups = _session_groups(doc, path, create=True)
    found = [(gi, hi) for gi, g in enumerate(groups)
             for hi, h in enumerate(g.get("hooks", [])) if _ours_hook(h, name)]
    if not found:
        groups.append({"matcher": MATCHER, "hooks": [handler]})
        return "added", False
    (first_g, first_h), extra = found[0], set(found[1:])
    merged = {k: v for k, v in groups[first_g]["hooks"][first_h].items()
              if k not in _OWNED_HOOK_KEYS} | handler
    if not extra and groups[first_g].get("matcher") == MATCHER \
            and groups[first_g]["hooks"][first_h] == merged:
        return "", False
    moved = False
    kept = []
    group = groups[first_g]
    for gj, g in enumerate(groups):
        hooks = g.get("hooks", [])
        rest = [h for hj, h in enumerate(hooks) if (gj, hj) not in extra]
        if len(rest) != len(hooks):
            g = {**g, "hooks": rest}
            if gj == first_g:
                group = g  # extra copies come after the first: its index stays
            elif not rest:
                moved = moved or gj < len(groups) - 1  # a later group moves up
                continue  # it held only a copy of ours
        kept.append(g)
    groups[:] = kept
    if group.get("matcher") == MATCHER:
        group["hooks"][first_h] = merged
    elif len(group["hooks"]) == 1:  # a group of its own: it keeps its place
        group["matcher"] = MATCHER
        group["hooks"][first_h] = merged
    else:  # shared with another tool's handler under another matcher: theirs stays
        moved = moved or first_h < len(group["hooks"]) - 1
        del group["hooks"][first_h]
        groups.append({"matcher": MATCHER, "hooks": [merged]})
    return "updated", moved


def _drop_hooks(doc: dict, path: Path, name: str | None) -> tuple[int, bool]:
    """Every handler of ours out; a group, SessionStart and hooks emptied by that go.
    Returns (how many, whether another tool's hook moved)."""
    groups = _session_groups(doc, path, create=False)
    if not groups:
        return 0, False
    dropped = 0
    moved = False
    kept = []
    for gi, g in enumerate(groups):
        hooks = g.get("hooks", [])
        rest = [h for h in hooks if not _ours_hook(h, name)]
        if len(rest) != len(hooks):
            dropped += len(hooks) - len(rest)
            later_here = any(not _ours_hook(h, name) for h in
                             hooks[next(i for i, h in enumerate(hooks)
                                        if _ours_hook(h, name)):])
            moved = moved or later_here or (not rest and gi < len(groups) - 1)
        if len(rest) == len(hooks):
            kept.append(g)
        elif rest:
            kept.append({**g, "hooks": rest})
    if not dropped:
        return 0, False
    groups[:] = kept
    if not groups:
        del doc["hooks"]["SessionStart"]
        if not doc["hooks"]:
            del doc["hooks"]
    return dropped, moved


_MOVED = ("note: a hook another tool added after this one moved up a place; Codex ties a "
          "hook's approval to its place, so it may ask you to approve that one again")


def _hooks_of(doc: dict, path: Path, name: str | None) -> list[tuple[object, dict]]:
    """(matcher, handler) of each handler of ours (for server ``name``; None: any)."""
    groups = _session_groups(doc, path, create=False) or []
    return [(g.get("matcher"), h) for g in groups for h in g.get("hooks", [])
            if _ours_hook(h, name)]


def _servers(doc: dict, path: Path, *, create: bool) -> dict | None:
    servers = doc.get("mcpServers")
    if servers is None:
        if not create:
            return None
        servers = doc["mcpServers"] = {}
    if not isinstance(servers, dict):
        raise _refused(path, 'holds "mcpServers" that isn\'t an object')
    return servers


def _not_ours(path: Path, name: str, entry: object) -> InstallError:
    if isinstance(entry, dict):
        kind = entry.get("type") or ("http" if entry.get("url") else "stdio")
        what = entry.get("url") or entry.get("command")
        shown = f"{kind}: {what}" if isinstance(what, str) else str(kind)
    else:
        shown = type(entry).__name__
    why = (f"{path} already has an MCP server named {name} that this install didn't write "
           f"({shown}): install under another name with --name, or remove that server first")
    return InstallError(f"{why}; {names.APP} changed nothing", why)


# --------------------------------------------------------------------------- TOML

_BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")


def _toml_doc(path: Path, text: str | None) -> dict:
    if text is None:
        return {}
    try:
        return tomllib.loads(text.lstrip(_BOM))
    except (tomllib.TOMLDecodeError, RecursionError) as e:
        raise _refused(path, f"isn't valid TOML ({e})") from e


def _toml_str(value: str) -> str:
    """A TOML string: a literal one (single quotes: a Windows path reads as written) when
    it can hold the value, else a basic one with escapes."""
    if "'" not in value and not any((ord(c) < 0x20 and c != "\t") or ord(c) == 0x7F
                                    for c in value):
        return f"'{value}'"
    escapes = {'"': '\\"', "\\": "\\\\", "\b": "\\b", "\t": "\\t", "\n": "\\n",
               "\f": "\\f", "\r": "\\r"}
    out = []
    for c in value:
        if c in escapes:
            out.append(escapes[c])
        elif ord(c) < 0x20 or ord(c) == 0x7F:
            out.append(f"\\u{ord(c):04x}")
        else:
            out.append(c)
    return '"' + "".join(out) + '"'


def _toml_key(key: str) -> str:
    return key if _BARE_KEY.fullmatch(key) else _toml_str(key)


def _toml_value(value: object) -> str:
    """A value as TOML; what it can't write (a date or time) raises TypeError."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return _toml_str(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float) and math.isfinite(value):
        return repr(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    if isinstance(value, dict):
        if not value:
            return "{}"
        return "{ " + ", ".join(f"{_toml_key(k)} = {_toml_value(v)}"
                                for k, v in value.items()) + " }"
    raise TypeError(type(value).__name__)


def _escaped(line: str, j: int) -> bool:
    k = j
    while k > 0 and line[k - 1] == "\\":
        k -= 1
    return (j - k) % 2 == 1


def _scan_line(line: str, state: str | None) -> str | None:
    """Whether a multi-line string is open after ``line`` (``\"\"\"`` or ``'''``),
    given the state before it. The text parsed, so it is well formed."""
    i, n = 0, len(line)
    while i < n:
        if state is not None:
            j = line.find(state, i)
            while state == '"""' and j > 0 and _escaped(line, j):
                j = line.find(state, j + 1)
            if j == -1:
                return state
            i = j + 3
            while i < n and line[i] == state[0]:  # quotes just before the closing three
                i += 1
            state = None
            continue
        c = line[i]
        if c == "#":
            return None
        if line.startswith('"""', i) or line.startswith("'''", i):
            state = line[i:i + 3]
            i += 3
        elif c == '"':
            i += 1
            while i < n and line[i] != '"':
                i += 2 if line[i] == "\\" else 1
            i += 1
        elif c == "'":
            j = line.find("'", i + 1)
            i = n if j == -1 else j + 1
        else:
            i += 1
    return state


def _header(line: str) -> tuple[str, ...] | None:
    """The key of a ``[table]`` or ``[[array]]`` header line."""
    s = line.lstrip(_BOM).strip()
    array = s.startswith("[[")
    i = 2 if array else 1
    keys: list[str] = []
    try:
        while True:
            while s[i] in " \t":
                i += 1
            if s[i] == '"':
                j = i + 1
                while s[j] != '"':
                    j += 2 if s[j] == "\\" else 1
                keys.append(tomllib.loads(f"k = {s[i:j + 1]}")["k"])
                i = j + 1
            elif s[i] == "'":
                j = s.index("'", i + 1)
                keys.append(s[i + 1:j])
                i = j + 1
            else:
                m = _BARE_KEY.match(s, i)
                if not m:
                    return None
                keys.append(m.group())
                i = m.end()
            while s[i] in " \t":
                i += 1
            if s[i] != ".":
                break
            i += 1
    except (IndexError, ValueError, tomllib.TOMLDecodeError):
        return None
    close = "]]" if array else "]"
    if not s.startswith(close, i):
        return None
    rest = s[i + len(close):].strip()
    if rest and not rest.startswith("#"):
        return None
    return tuple(keys)


def _structure(lines: list[str]) -> tuple[list[tuple[int, tuple[str, ...]]], list[bool]]:
    """(line index, key) of every table header, and for each line whether it lies inside
    a multi-line string."""
    heads = []
    inside = []
    state = None
    for i, line in enumerate(lines):
        inside.append(state is not None)
        if state is None and line.lstrip(_BOM).lstrip().startswith("["):
            key = _header(line)
            if key:
                heads.append((i, key))
        state = _scan_line(line, state)
    return heads, inside


def _marker(client: str) -> str:
    return f"# Added by `{names.APP} install {client}`; `--remove` takes it out."


def _table_spans(lines: list[str], key: tuple[str, ...], marker: str) -> list[tuple[int, int]]:
    """Line ranges [start, end) of the table ``key`` and its sub-tables: from the header
    (or our marker just above it, with the one blank line install writes above that) to
    the next header, less the blank and comment lines (outside multi-line strings) that
    lead into that one."""
    heads, inside = _structure(lines)
    spans = []
    for n, (i, k) in enumerate(heads):
        if k[:len(key)] != key:
            continue
        end = heads[n + 1][0] if n + 1 < len(heads) else len(lines)
        while end > i + 1 and not inside[end - 1] and (
                not lines[end - 1].strip() or lines[end - 1].lstrip().startswith("#")):
            end -= 1
        above = lines[i - 1].lstrip(_BOM).rstrip("\r\n") if i > 0 else None
        start = i
        if above == marker:
            start = i - 1
            if start > 0 and lines[start - 1] in ("\n", "\r\n"):
                start -= 1  # the blank line install writes before its marker
        spans.append((start, end))
    return spans


def toml_block(client: str, name: str, entry: dict, nl: str = "\n") -> list[str]:
    """Our table, as written: the marker, the header, one line per key."""
    return ([_marker(client) + nl, f"[mcp_servers.{_toml_key(name)}]{nl}"]
            + [f"{_toml_key(k)} = {_toml_value(v)}{nl}" for k, v in entry.items()])


def _toml_without(doc: dict, name: str) -> dict:
    servers = dict(doc.get("mcp_servers") or {})
    servers.pop(name, None)
    out = {k: v for k, v in doc.items() if k != "mcp_servers"}
    if servers:
        out["mcp_servers"] = servers
    return out


def _toml_change(path: Path, text: str | None, client: str, name: str,
                 entry: dict | None) -> str:
    """``text`` with the server table ``name`` set to ``entry`` (None: taken out), and
    nothing else changed: the result is parsed again and compared, or refused."""
    doc = _toml_doc(path, text)
    nl = _newline(text)
    lines = (text or "").splitlines(keepends=True)
    if lines and not lines[-1].endswith(("\n", "\r")):
        lines[-1] += nl
    bom = lines[0].startswith(_BOM) if lines else False
    if bom:
        lines[0] = lines[0][1:]
    spans = _table_spans(lines, ("mcp_servers", name), _marker(client))
    if name in (doc.get("mcp_servers") or {}) and not spans:
        raise _refused(path, f"defines mcp_servers.{name} inline or with dotted keys, which "
                       f"install can't edit safely: write it as a [mcp_servers.{name}] "
                       "table, or remove it")
    try:
        block = toml_block(client, name, entry, nl) if entry is not None else []
    except TypeError as e:
        raise _refused(path, f"holds a {e} value in [mcp_servers.{name}] that install can't "
                       "write back; change that entry by hand") from e
    if spans:
        first = spans[0][0]
        for start, end in reversed(spans):  # every later span lies after the first
            del lines[start:end]
        if block:
            lines[first:first] = ([nl] if first > 0 else []) + block
    elif block:
        lines.extend(([nl] if lines else []) + block)  # our blank line, then our table
    after = "".join(lines)
    if bom:
        after = _BOM + after
    layout = _refused(path, "is laid out in a way install's edit couldn't keep exactly (it "
                      f"would change more than its own table); add the [mcp_servers.{name}] "
                      "table by hand, as the docs show")
    try:
        parsed = tomllib.loads(after.lstrip(_BOM))
    except (tomllib.TOMLDecodeError, RecursionError):  # e.g. mcp_servers written inline
        raise layout from None
    if _toml_without(parsed, name) != _toml_without(doc, name) or (
            (parsed.get("mcp_servers") or {}).get(name) != entry):
        raise layout
    return after


# --------------------------------------------------------------------------- commands


def _plain(arg: str, windows: bool) -> bool:
    """A word every shell a client may use (PowerShell, cmd; sh, bash, zsh, fish) passes
    as it is."""
    return bool(re.fullmatch(r"[\w.:\\/-]+" if windows else r"[\w.:/-]+", arg))


def _ps_quote(arg: str) -> str:
    return "'" + re.sub(f"([{_PS_QUOTES}])", r"\1\1", arg) + "'"


def _sh_quote(arg: str) -> str:
    """Single quotes, with a quote or a backslash written outside them, so sh, bash, zsh
    and fish read it alike (fish reads ``\\'`` inside single quotes as a quote)."""
    out = []
    for c in arg:
        out.append({"'": "'\"'\"'", "\\": "'\"\\\\\"'"}.get(c, c))
    return "'" + "".join(out) + "'"


def shell_command(argv: list[str], *, windows: bool) -> str:
    """A Codex hook's command: plain words when every argument is one, else PowerShell's
    call operator with single quotes on Windows (Codex runs hooks in PowerShell there,
    where a line starting with a quoted path is only a string), single quotes elsewhere."""
    if any(c in a for a in argv for c in "\n\r\x00"):
        raise InstallError("a path holds a line break or NUL; no shell command can carry it")
    if all(_plain(a, windows) for a in argv):
        return " ".join(argv)
    if windows:
        return "& " + " ".join(_ps_quote(a) for a in argv)
    return " ".join(_sh_quote(a) for a in argv)


def command_words(command: str, *, windows: bool) -> list[str]:
    """The arguments of a command line as its shell reads them: PowerShell's or cmd's
    quoting on Windows (single or double quotes), POSIX quoting elsewhere."""
    if windows:
        body = command[2:] if command.startswith("& ") else command
        words = []
        for m in re.finditer(r"'((?:[^']|'')*)'|\"([^\"]*)\"|(\S+)", body):
            if m.group(1) is not None:
                words.append(re.sub(f"([{_PS_QUOTES}])\\1", r"\1", m.group(1)))
            else:
                words.append(m.group(2) if m.group(2) is not None else m.group(3))
        return words
    try:
        return shlex.split(command)
    except ValueError:
        return command.split()


def _claude_hook(t: Target) -> dict:
    return {"type": "command", "command": t.exe, "args": t.hook_argv()[1:],
            "timeout": HOOK_TIMEOUT}


def _codex_hook(t: Target, platform: str) -> dict:
    return {"type": "command",
            "command": shell_command(t.hook_argv(), windows=platform == "win32"),
            "timeout": HOOK_TIMEOUT}


def _with_server(existing: object, t: Target, *, claude: bool) -> dict:
    """Our server entry: the command and its arguments ours, any key the user added kept
    (an env, a timeout, a cwd)."""
    entry = dict(existing) if isinstance(existing, dict) else {}
    if claude:
        entry["type"] = "stdio"
    entry["command"] = t.exe
    entry["args"] = t.server_argv()[1:]
    return entry


def _shown(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


# --------------------------------------------------------------------------- plans


def _home(home: Path | None) -> Path | None:
    if home is not None:
        return home
    try:
        return Path.home()
    except RuntimeError:  # a uid with no home folder
        return None


def _context(env: Mapping[str, str] | None, home: Path | None,
             platform: str | None) -> tuple[Mapping[str, str], Path | None, str]:
    return (os.environ if env is None else env, _home(home),
            sys.platform if platform is None else platform)


def _require(folder: Path, client: str) -> None:
    if not folder.is_dir():
        raise InstallError(f"{folder} doesn't exist: is {TITLES[client]} installed on this "
                           "machine? It makes that folder the first time it starts; start it "
                           f"once, then run install again ({names.APP} changed nothing)")


def plan(client: str, t: Target, *, remove: bool = False, env: Mapping[str, str] | None = None,
         home: Path | None = None, platform: str | None = None) -> list[Change]:
    """What install (or ``--remove``) would change, file by file. Raises InstallError
    before anything is written when any file can't be changed safely."""
    env, home, platform = _context(env, home, platform)
    if client not in CLIENTS:
        raise InstallError(f"unknown client {client!r}: {' or '.join(CLIENTS)}")
    blocking = [] if remove or not t.store_problem else [t.store_problem]
    failed: InstallError | None = None
    changes: list[Change] = []
    try:
        changes = (_plan_claude(t, remove, env, home) if client == "claude-code"
                   else _plan_codex(t, remove, env, home, platform))
    except InstallError as e:  # every reason at once: a user fixes them in one round
        failed = e
        blocking.append(e.short)
    if not remove:
        try:
            blocking += _client_env_problems(client, t, env, home)
        except InstallError as e:  # a file the plan already refused is said once
            if e.short not in blocking:
                blocking.append(e.short)
    if failed is not None and blocking == [failed.short]:
        raise failed  # the one reason, in its own words
    if blocking:
        listed = blocking[0] if len(blocking) == 1 else "; and ".join(
            f"({n}) {b}" for n, b in enumerate(blocking, 1))
        raise InstallError(f"{listed}; {names.APP} changed nothing. Run install again "
                           "after that", "; ".join(blocking))
    return changes


def _plan_claude(t: Target, remove: bool, env: Mapping[str, str],
                 home: Path | None) -> list[Change]:
    settings_path, state_path = claude_files(env, home)
    _require(settings_path.parent, "claude-code")

    state_text = _read(state_path)
    state = _json_doc(state_path, state_text)
    servers = _servers(state, state_path, create=False) or {}
    said: list[str] = []
    changed = False
    if remove:
        for name in [n for n, e in servers.items() if _server_options(e) is not None
                     and (t.name is None or n == t.name)]:
            del state["mcpServers"][name]
            said.append(f"memory server {name} (user scope): removed")
            changed = True
        if t.name is not None and t.name in servers and _server_options(
                servers[t.name]) is None:
            said.append(f"memory server {t.name}: not this install's, left as it is")
        if changed and not state["mcpServers"]:  # emptied by us: gone
            del state["mcpServers"]
    else:
        existing = servers.get(t.server)
        if existing is not None and _server_options(existing) is None:
            raise _not_ours(state_path, t.server, existing)
        entry = _with_server(existing, t, claude=True)
        if entry != existing:
            _servers(state, state_path, create=True)[t.server] = entry
            said.append(f"memory server {t.server} (user scope): "
                        f"{'updated' if existing else 'added'}")
            said.append(f"  \"{t.server}\": " + _ours_shown(
                entry, {k: entry[k] for k in ("type", "command", "args")}))
            changed = True
    changes = [_json_change(state_path, state_text, state, changed, said)]

    settings_text = _read(settings_path)
    settings = _json_doc(settings_path, settings_text)
    said = []
    if remove:
        dropped, moved = _drop_hooks(settings, settings_path, t.name)
        changed = bool(dropped)
        if dropped:
            said.append("session-start hook: removed")
    else:
        handler = _claude_hook(t)
        done, moved = _put_hook(settings, settings_path, handler, t.server)
        changed = bool(done)
        if done:
            said.append(f"session-start hook (SessionStart, {MATCHER}): {done}")
            said.append(f"  {_shown(handler)}")
    changes.append(_json_change(settings_path, settings_text, settings, changed, said))
    return changes


def _json_change(path: Path, before: str | None, doc: dict, changed: bool,
                 said: list[str]) -> Change:
    return Change(path, before, _json_text(doc, before) if changed else None, said)


def _ours_shown(entry: dict, ours: dict) -> str:
    """Our part of an entry as written; any key the user added is kept, never shown
    (an env can hold a token)."""
    kept = sorted(set(entry) - set(ours))
    return _shown(ours) + (f" (kept as they are: {', '.join(kept)})" if kept else "")


def _codex_config_hooks(doc: dict, name: str | None) -> list[tuple[object, dict]]:
    """Handlers of ours declared in config.toml's own [hooks] (an earlier hand install)."""
    hooks = doc.get("hooks")
    groups = hooks.get("SessionStart") if isinstance(hooks, dict) else None
    if not isinstance(groups, list):
        return []
    return [(g.get("matcher"), h) for g in groups if isinstance(g, dict)
            and isinstance(g.get("hooks"), list) for h in g["hooks"] if _ours_hook(h, name)]


def _plan_codex(t: Target, remove: bool, env: Mapping[str, str], home: Path | None,
                platform: str) -> list[Change]:
    config_path, hooks_path = codex_files(env, home)
    _require(config_path.parent, "codex")

    config_text = _read(config_path)
    config = _toml_doc(config_path, config_text)
    servers = config.get("mcp_servers") or {}
    if not isinstance(servers, dict):
        raise _refused(config_path, "holds mcp_servers that isn't a table")
    said: list[str] = []
    after = config_text
    if remove:
        for name in [n for n, e in servers.items() if _server_options(e) is not None
                     and (t.name is None or n == t.name)]:
            after = _toml_change(config_path, after, "codex", name, None)
            said.append(f"memory server [mcp_servers.{name}]: removed")
        if t.name is not None and t.name in servers and _server_options(
                servers[t.name]) is None:
            said.append(f"memory server {t.name}: not this install's, left as it is")
    else:
        existing = servers.get(t.server)
        if existing is not None and _server_options(existing) is None:
            raise _not_ours(config_path, t.server, existing)
        entry = _with_server(existing, t, claude=False)
        if entry != existing:
            after = _toml_change(config_path, config_text, "codex", t.server, entry)
            said.append(f"memory server [mcp_servers.{t.server}]: "
                        f"{'updated' if existing else 'added'}")
            ours = {k: entry[k] for k in ("command", "args")}
            said.extend("  " + line.rstrip("\n")
                        for line in toml_block("codex", t.server, ours)[1:])
            kept = sorted(set(entry) - set(ours))
            if kept:
                said.append(f"  (kept as they are: {', '.join(kept)})")
    changes = [Change(config_path, config_text, None if after == config_text else after, said)]

    hooks_text = _read(hooks_path)
    hooks_doc = _json_doc(hooks_path, hooks_text)
    unknown = [k for k in hooks_doc if k not in ("description", "hooks")]
    if unknown:
        raise _refused(hooks_path, f"holds keys Codex refuses there ({', '.join(unknown)})")
    in_config = _codex_config_hooks(config, None if remove else t.server)
    handler = _codex_hook(t, platform)
    said = []
    changed = False
    if remove:
        dropped, moved = _drop_hooks(hooks_doc, hooks_path, t.name)
        changed = bool(dropped)
        if dropped:
            said.append("session-start hook: removed")
            if moved:
                said.append(_MOVED)
        if in_config:
            said.append(f"note: {config_path} runs the hook too, in its own [hooks]: install "
                        "never edits those; delete that [[hooks.SessionStart]] block by hand")
    elif in_config:
        if in_config != [(MATCHER, handler)] or _hooks_of(hooks_doc, hooks_path, t.server):
            raise InstallError(
                f"{config_path} already runs the {names.APP} hook in its own [hooks] "
                "([[hooks.SessionStart]]), not as this install writes it, and Codex would run "
                f"both. Delete that block from {config_path} and run install again "
                f"({names.APP} changed nothing)")
        said.append(f"session-start hook: already in {config_path}")
    else:
        done, moved = _put_hook(hooks_doc, hooks_path, handler, t.server)
        changed = bool(done)
        if done:
            said.append(f"session-start hook (SessionStart, {MATCHER}): {done}")
            said.append(f"  {_shown(handler)}")
            if moved:
                said.append(_MOVED)
    changes.append(_json_change(hooks_path, hooks_text, hooks_doc, changed, said))
    return changes


# --------------------------------------------------------------------------- writing


def _lock_path(client: str, env: Mapping[str, str], home: Path | None) -> Path:
    """One install per client's files at a time, whatever data folder or temporary
    folder each process resolves: a lock beside the client's own settings."""
    files = claude_files(env, home) if client == "claude-code" else codex_files(env, home)
    folder = files[0].parent
    _require(folder, client)
    return folder / f".{names.APP}-install.lock"


def apply(client: str, t: Target, *, remove: bool = False,
          env: Mapping[str, str] | None = None, home: Path | None = None,
          platform: str | None = None) -> list[Change]:
    """Plan and write, one install per client at a time; a file that changed after it
    was read is planned again from what it holds now."""
    env, home, platform = _context(env, home, platform)
    with oslock.exclusive(str(_lock_path(client, env, home)), wait=30) as held:
        if not held:
            raise InstallError("another install for this client is still running; run this "
                               "one again after it")
        for _ in range(_ATTEMPTS):
            changes = plan(client, t, remove=remove, env=env, home=home, platform=platform)
            try:
                _write_all(changes)
            except _Moved:
                continue
            return changes
    raise InstallError("a file kept changing while install wrote it (a running client "
                       "rewriting it?); close the client and run install again")


def _unwritable(real: Path) -> str | None:
    """Why ``real`` can't be replaced (or made), checked before any file is written."""
    if real.exists() and not os.access(real, os.W_OK):
        return f"{real} is read-only"
    folder = real.parent
    if folder.exists() and not os.access(folder, os.W_OK):
        return f"{folder} can't be written in"
    return None


def _private(path: Path, data: bytes) -> None:
    """``path`` made new with ``data``, readable by its owner only from its first byte
    (the files hold what the user's settings hold: tokens, say)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def backup_path(path: Path) -> Path:
    real = Path(os.path.realpath(path))
    return real.with_name(real.name + BACKUP_SUFFIX)


def _write_all(changes: list[Change]) -> None:
    """Every changed file, if it still holds what was read (else ``_Moved``: a plan
    made again from what the files hold then, an earlier one written included, comes to
    the same result). Whatever can be checked is checked for every file first; a write
    that fails anyway (a Windows ACL, which os.access doesn't see) puts back the files
    this run already wrote, so a refusal changes nothing."""
    todo = []
    for c in changes:
        if not c.changed:
            continue
        real = Path(os.path.realpath(c.path))  # a symlinked dotfile stays a symlink
        problem = _unwritable(real)
        if problem:
            raise InstallError(f"{problem}; {names.APP} changed nothing. Make it writable, "
                               "then run install again", problem)
        try:
            data = (c.after or "").encode("utf-8")
        except UnicodeEncodeError as e:  # a path that names an unpaired surrogate
            raise InstallError(f"a value for {c.path} holds a character no UTF-8 file can "
                               f"hold ({e.reason}); {names.APP} changed nothing") from e
        todo.append((c, real, data))
    done: list[tuple[Path, bytes | None]] = []  # (file, its bytes before; None: it was new)
    for c, real, data in todo:
        if _read(real) != c.before:
            raise _Moved
        before = real.read_bytes() if c.before is not None else None
        try:
            real.parent.mkdir(parents=True, exist_ok=True)
            _replace(real, data, keep_mode=before is not None)
        except OSError as e:
            stuck = _undo(done)
            undone = (f"{names.APP} changed nothing (it put back what it had written)"
                      if not stuck else f"{', '.join(map(str, stuck))} couldn't be put back "
                      "as it was")
            raise InstallError(f"can't write {c.path}: {e.strerror or e}; {undone}") from e
        done.append((real, before))
    # The copies only once every file is written: a run that is undone leaves the copies
    # of the last run that wasn't.
    for real, before in done:
        if before is not None:
            saved = real.with_name(real.name + BACKUP_SUFFIX)
            try:
                if saved.exists():  # our own copy, even one a read-only file left read-only
                    os.chmod(saved, stat.S_IREAD | stat.S_IWRITE)
                    saved.unlink()
                _private(saved, before)
            except OSError as e:
                raise InstallError(f"{real} is written, but its copy {saved} couldn't be "
                                   f"({e.strerror or e})") from e


def _replace(real: Path, data: bytes, *, keep_mode: bool) -> None:
    """``real`` replaced whole: a private temporary file renamed over it."""
    temporary = real.with_name(f".{real.name}.{os.getpid()}.{names.APP}.tmp")
    try:
        _private(temporary, data)
        if keep_mode:
            os.chmod(temporary, stat.S_IMODE(os.stat(real).st_mode))
        _win_retry(lambda: os.replace(temporary, real))
    finally:
        try:
            temporary.unlink()
        except OSError:
            pass


def _undo(done: list[tuple[Path, bytes | None]]) -> list[Path]:
    """The files of ``done`` as they were; the ones that couldn't be put back."""
    stuck = []
    for real, before in reversed(done):
        try:
            if before is None:
                real.unlink()
            else:
                _replace(real, before, keep_mode=True)
        except OSError:
            stuck.append(real)
    return stuck


# --------------------------------------------------------------------------- checks


def _our_names(client: str, env: Mapping[str, str], home: Path | None) -> list[str]:
    """The names of this install's servers in ``client``'s files."""
    if client == "claude-code":
        _, state_path = claude_files(env, home)
        servers = _servers(_json_doc(state_path, _read(state_path)), state_path,
                           create=False) or {}
    else:
        config_path, _ = codex_files(env, home)
        servers = _toml_doc(config_path, _read(config_path)).get("mcp_servers") or {}
    return [n for n, e in servers.items() if _server_options(e) is not None] if isinstance(
        servers, dict) else []


def _client_env_problems(client: str, t: Target, env: Mapping[str, str],
                         home: Path | None) -> list[str]:
    """Values a client's own configuration gives processes it starts that disagree with
    this terminal's: Claude Code's settings ``env`` (it reaches every command Claude Code
    runs, an agent's own CLI calls included) and the env of our server entry
    while it isn't started with ``--data-dir`` yet (before install, those values chose the
    agents' folder, project and store; a ``--data-dir`` process ignores them, so
    installing over them would move the agents off their memory without a word). Folders
    and stores are compared as the settings code resolves them, never by name."""
    sources: list[tuple[str, object]] = []
    if client == "claude-code":
        settings_path, state_path = claude_files(env, home)
        sources.append((f'{settings_path} "env"',
                        _json_doc(settings_path, _read(settings_path)).get("env")))
        entry = (_servers(_json_doc(state_path, _read(state_path)), state_path,
                          create=False) or {}).get(t.server)
    else:
        config_path, _ = codex_files(env, home)
        servers = _toml_doc(config_path, _read(config_path)).get("mcp_servers")
        entry = servers.get(t.server) if isinstance(servers, dict) else None
    options = _server_options(entry)  # ours (another tool's server is its own)
    if options is not None and DATA_DIR_OPTION not in options:
        sources.append((f"the {t.server} server's env", entry.get("env")))
    out = []
    for where, values in sources:
        if not isinstance(values, dict):
            continue
        given = {k: v for k, v in values.items() if isinstance(v, str) and v.strip()}
        if names.DATA_DIR_ENV in given:
            value = given[names.DATA_DIR_ENV]
            try:
                theirs = str(paths.data_dir({names.DATA_DIR_ENV: value}, home=home).path)
            except RuntimeError:
                theirs = value
            if not _same_path(theirs, t.data_dir):
                out.append(f"{where} sets {names.DATA_DIR_ENV}={value}, so what the client "
                           f"starts with it uses that folder, while this terminal uses "
                           f"{t.data_dir}: set the same in this terminal to use that folder "
                           "everywhere, or remove it there")
        if names.PROJECT_ENV in given:
            value = given[names.PROJECT_ENV]
            try:
                same = slugify(value) == t.project
            except InvalidInput:
                same = False
            if not same:
                out.append(f"{where} sets {names.PROJECT_ENV}={value}, so what the client "
                           "starts with it uses that project, while this terminal pins "
                           f"{t.project or 'none'}: set the same in this terminal, or remove "
                           "it there")
        stores = [k for k in STORE_SETTINGS_ENV if k in given]
        if stores and names.DATA_DIR_ENV not in given:  # (a folder of its own: said above)
            # the client's processes resolve this terminal's folder, plus what it sets
            theirs = {**env, names.DATA_DIR_ENV: t.data_dir, **given}
            problem = _client_store_problem(where, stores, theirs, t.data_dir, env)
            if problem:
                out.append(problem)
    return out


def _client_store_problem(where: str, keys: list[str], theirs_env: Mapping[str, str],
                          data_dir: str, env: Mapping[str, str]) -> str | None:
    """Whether the store a client's env leads its processes to differs from the one a
    ``--data-dir`` process uses, both as the settings code resolves them."""
    try:
        pinned, _ = local_store(_pinned_env(env, data_dir))
    except SettingsError:
        return None  # the terminal's own check says it
    try:
        today, _ = local_store(theirs_env)
    except SettingsError as e:
        today = None
        said = f"settings that can't be used ({e})"
    else:
        if _same_store(today, pinned):
            return None
        said = f"the store {_store_label(today)}"
    named = " and ".join(keys)
    # an application's, usually: the data folder's config.env outranks it
    fix = (f"to use the data folder's everywhere, {_keep_memory_here(data_dir)}; or "
           f"remove {named} there")
    return (f"{where} sets {named}, so what the client starts with it uses {said}, while "
            f"the memory's processes use {_store_label(pinned)}: {fix}")


def status(client: str, t: Target, *, env: Mapping[str, str] | None = None,
           home: Path | None = None, platform: str | None = None) -> list[Check]:
    """``--check``: each part of the install as it is now, against what install would
    write with this terminal's values. ``t.name`` None: every server of this install's
    (the default name when there is none)."""
    env, home, platform = _context(env, home, platform)
    if client not in CLIENTS:
        raise InstallError(f"unknown client {client!r}: {' or '.join(CLIENTS)}")
    try:
        found = [t.name] if t.name is not None else (_our_names(client, env, home)
                                                    or [names.APP])
        out: list[Check] = []
        if t.store_problem:
            out.append(Check(FAIL, client, t.store_problem))
        for name in found:
            one = Target(t.exe, t.data_dir, t.data_dir_source, t.project, name,
                         t.store_problem, t.agent, t.niche)
            out += (_status_claude(one, env, home, platform) if client == "claude-code"
                    else _status_codex(one, env, home, platform))
            out += [Check(WARN, client, text) for text in _client_env_problems(
                client, one, env, home)]
        return out
    except InstallError as e:
        return [Check(FAIL, client, e.short)]


def _valid_stored_agent(value: str) -> str | None:
    try:
        return slugify_agent(value)
    except InvalidInput:
        return None


def _valid_stored_niche(value: str) -> str | None:
    try:
        return validate_niche_path(value)
    except InvalidInput:
        return None


def _differences(t: Target, exe: object, options: Mapping[str, str]) -> list[str]:
    """How a server's or hook's command and pinned values differ from this terminal's."""
    out = []
    if t.exe and exe != t.exe:
        out.append(f"starts {exe}, this terminal runs {t.exe}")
    folder = options.get(DATA_DIR_OPTION)
    if folder != t.data_dir:
        out.append(f"uses the data folder {folder or '(none given)'}, this terminal uses "
                   f"{t.data_dir}")
    project = options.get(PROJECT_OPTION)
    if project != t.project:
        out.append(f"pins project {project or '(none)'}, this terminal "
                   f"{'pins ' + t.project if t.project else 'pins none'}")
    stored_agent = options.get(AGENT_OPTION)
    if stored_agent is not None and _valid_stored_agent(stored_agent) is None:
        out.append(f"pins invalid agent {stored_agent!r}")
    elif t.agent is not None and stored_agent != t.agent:
        out.append(f"pins agent {stored_agent or '(none)'}, expected {t.agent}")
    stored_niche = options.get(NICHE_OPTION)
    if stored_niche is not None and _valid_stored_niche(stored_niche) is None:
        out.append(f"pins invalid department {stored_niche!r}")
    elif t.niche is not None and stored_niche != t.niche:
        out.append(f"pins department {stored_niche or '(none)'}, expected {t.niche}")
    return out


def _identity_note(options: Mapping[str, str]) -> str:
    bits = []
    if options.get(AGENT_OPTION):
        bits.append(f"agent {options[AGENT_OPTION]}")
    if options.get(NICHE_OPTION):
        bits.append(f"department {options[NICHE_OPTION]}")
    return f" ({', '.join(bits)})" if bits else ""


def _rerun_hint(t: Target, *option_sets: Mapping[str, str] | None) -> str:
    """Remediation suffix that preserves ``--name`` and any valid pinned ``--agent``/``--niche``
    so running the suggested command never targets the wrong server or wipes identity pins."""
    bits = []
    if t.server != names.APP:
        bits.append(f"--name {t.server}")
    agent = t.agent
    if agent is None:
        for opts in option_sets:
            if opts and opts.get(AGENT_OPTION) and _valid_stored_agent(opts[AGENT_OPTION]):
                agent = opts[AGENT_OPTION]
                break
    niche = t.niche
    if niche is None:
        for opts in option_sets:
            if opts and opts.get(NICHE_OPTION) and _valid_stored_niche(opts[NICHE_OPTION]):
                niche = opts[NICHE_OPTION]
                break
    if agent:
        bits.append(f"{AGENT_OPTION} {agent}")
    if niche:
        bits.append(f"{NICHE_OPTION} {niche}")
    return (" with " + " ".join(bits)) if bits else ""


def _identity_mismatch_diffs(server_opts: Mapping[str, str] | None,
                             hook_opts: Mapping[str, str] | None) -> list[str]:
    if server_opts is None or hook_opts is None:
        return []
    diffs = []
    if server_opts.get(AGENT_OPTION) != hook_opts.get(AGENT_OPTION):
        diffs.append(f"server pins agent {server_opts.get(AGENT_OPTION) or '(none)'}, "
                     f"hook pins {hook_opts.get(AGENT_OPTION) or '(none)'}")
    if server_opts.get(NICHE_OPTION) != hook_opts.get(NICHE_OPTION):
        diffs.append(f"server pins department {server_opts.get(NICHE_OPTION) or '(none)'}, "
                     f"hook pins {hook_opts.get(NICHE_OPTION) or '(none)'}")
    return diffs


def _gone(topic: str, exe: object) -> list[Check]:
    if isinstance(exe, str) and exe and not Path(exe).is_file():
        return [Check(FAIL, topic, f"its command {exe} doesn't exist any more, so every start "
                      "fails; run install again")]
    return []


def _hook_check(t: Target, topic: str, where: Path, matcher: object, handler: dict,
                argv: list, timeout: object, *,
                server_opts: Mapping[str, str] | None = None) -> list[Check]:
    exe = argv[0] if argv else None
    hook_opts = _options(argv, HOOK_ARGS) or _hook_options(handler) or {}
    diffs = _differences(t, exe, hook_opts)
    if matcher != MATCHER:
        diffs.append(f"runs on {matcher!r}, install writes {MATCHER!r}")
    if timeout != HOOK_TIMEOUT:
        diffs.append(f"has timeout {timeout}, install writes {HOOK_TIMEOUT}")
    diffs += _identity_mismatch_diffs(server_opts, hook_opts)
    keep = _rerun_hint(t, server_opts, hook_opts)
    return _gone(topic, exe) + [Check(FAIL, topic, f"{'; '.join(diffs)}: run install again{keep}")
                                if diffs else Check(OK, topic, f"in {where}")]


def _not_installed(client: str) -> Check:
    return Check(FAIL, client, f"not installed ({names.APP} install {client} connects it)")


def _status_claude(t: Target, env: Mapping[str, str], home: Path | None,
                   platform: str = sys.platform) -> list[Check]:
    settings_path, state_path = claude_files(env, home)
    out: list[Check] = []
    state = _json_doc(state_path, _read(state_path))
    entry = (_servers(state, state_path, create=False) or {}).get(t.server)
    settings = _json_doc(settings_path, _read(settings_path))
    hooks = _hooks_of(settings, settings_path, t.server)
    options = _server_options(entry)
    if options is None and not hooks:
        out.append(_not_installed("claude-code") if entry is None else Check(
            WARN, "claude-code server", f"the server {t.server} in {state_path} isn't this "
            "install's"))
        return out
    topic = "claude-code server"
    if entry is None:
        out.append(Check(FAIL, topic, f"no memory server {t.server} in {state_path}"))
    elif options is None:
        out.append(Check(WARN, topic, f"the server {t.server} in {state_path} isn't this "
                         "install's"))
    else:
        diffs = _differences(t, entry.get("command"), options)
        out += _gone(topic, entry.get("command"))
        keep = _rerun_hint(t, options)
        out.append(Check(FAIL, topic, f"{t.server} {'; '.join(diffs)}: run install again{keep}")
                   if diffs else Check(OK, topic,
                                       f"{t.server} (user scope){_identity_note(options)} in {state_path}"))
    projects = state.get("projects")
    if isinstance(projects, dict):
        shadows = sorted(p for p, v in projects.items() if isinstance(v, dict)
                         and isinstance(v.get("mcpServers"), dict)
                         and t.server in v["mcpServers"])
        if shadows:
            out.append(Check(WARN, topic, f"a server named {t.server} set for one project "
                             f"replaces it there: {', '.join(shadows)}"))
    topic = "claude-code hook"
    if not hooks:
        out.append(Check(FAIL, topic, f"no session-start hook in {settings_path}"))
    else:
        matcher, handler = hooks[0]
        args = handler.get("args") if isinstance(handler.get("args"), list) else None
        argv = [handler.get("command"), *args] if args is not None else command_words(
            str(handler.get("command")), windows=platform == "win32")
        out += _hook_check(t, topic, settings_path, matcher, handler, argv,
                           handler.get("timeout"), server_opts=options)
        if len(hooks) > 1:
            out.append(Check(WARN, topic, f"{len(hooks)} copies in {settings_path}; install "
                             "keeps one"))
    if settings.get("disableAllHooks") is True:
        out.append(Check(WARN, topic, f"{settings_path} turns every hook off "
                         "(disableAllHooks)"))
    return out


def _status_codex(t: Target, env: Mapping[str, str], home: Path | None,
                  platform: str) -> list[Check]:
    config_path, hooks_path = codex_files(env, home)
    out: list[Check] = []
    config = _toml_doc(config_path, _read(config_path))
    servers = config.get("mcp_servers") or {}
    entry = servers.get(t.server) if isinstance(servers, dict) else None
    options = _server_options(entry)
    hooks = _hooks_of(_json_doc(hooks_path, _read(hooks_path)), hooks_path, t.server)
    in_config = _codex_config_hooks(config, t.server)
    if options is None and not hooks and not in_config:
        out.append(_not_installed("codex") if entry is None else Check(
            WARN, "codex server", f"[mcp_servers.{t.server}] in {config_path} isn't this "
            "install's"))
        return out
    topic = "codex server"
    if entry is None:
        out.append(Check(FAIL, topic, f"no [mcp_servers.{t.server}] in {config_path}"))
    elif options is None:
        out.append(Check(WARN, topic, f"[mcp_servers.{t.server}] in {config_path} isn't this "
                         "install's"))
    else:
        diffs = _differences(t, entry.get("command"), options)
        if entry.get("enabled") is False:
            diffs.append("is turned off (enabled = false)")
        out += _gone(topic, entry.get("command"))
        keep = _rerun_hint(t, options)
        out.append(Check(FAIL, topic, f"{t.server} {'; '.join(diffs)}: run install again{keep}")
                   if diffs else Check(OK, topic,
                                       f"[mcp_servers.{t.server}]{_identity_note(options)} in {config_path}"))
    topic = "codex hook"
    windows = platform == "win32"
    if not hooks and not in_config:
        out.append(Check(FAIL, topic, f"no session-start hook in {hooks_path}"))
    for where, found in ((hooks_path, hooks), (config_path, in_config)):
        if found:
            matcher, handler = found[0]
            win_cmd = handler.get("commandWindows") or handler.get("command_windows")
            command = win_cmd if windows and win_cmd else handler.get("command")
            argv = command_words(str(command), windows=windows)
            checked = _hook_check(t, topic, where, matcher, handler, argv,
                                  handler.get("timeout", 600), server_opts=options)
            if checked[-1].status == OK:
                checked[-1] = Check(OK, topic, checked[-1].text + "; Codex runs it once you "
                                    "trust it in /hooks")
            out += checked
    if len(hooks) + len(in_config) > 1:
        out.append(Check(WARN, topic, f"{len(hooks) + len(in_config)} copies ({hooks_path}, "
                         f"{config_path}): Codex runs each"))
    features = config.get("features")
    if isinstance(features, dict) and False in (features.get("hooks"),
                                                features.get("codex_hooks")):
        out.append(Check(WARN, topic, f"{config_path} turns hooks off ([features] hooks = "
                         "false)"))
    return out


def _installed(client: str, env: Mapping[str, str], home: Path | None) -> bool:
    """Whether any entry of this install (any name) is in ``client``'s files."""
    if _our_names(client, env, home):
        return True
    if client == "claude-code":
        settings_path, _ = claude_files(env, home)
        return bool(_hooks_of(_json_doc(settings_path, _read(settings_path)), settings_path,
                              None))
    config_path, hooks_path = codex_files(env, home)
    return bool(_codex_config_hooks(_toml_doc(config_path, _read(config_path)), None)) or bool(
        _hooks_of(_json_doc(hooks_path, _read(hooks_path)), hooks_path, None))


def installed_checks(env: Mapping[str, str] | None = None, home: Path | None = None,
                     platform: str | None = None) -> list[Check]:
    """For doctor: each client holding this install's entries, under any name, checked
    against this terminal. A difference is a warning there (the store works; a client
    may be using another one); nothing at all is said where no client was connected."""
    env, home, platform = _context(env, home, platform)
    out: list[Check] = []
    for client in CLIENTS:
        if home is None and not env.get("CLAUDE_CONFIG_DIR" if client == "claude-code"
                                        else "CODEX_HOME"):
            continue  # no home and no folder named for it: no client was connected here
        try:
            if not _installed(client, env, home):
                continue
            t = target(env=env, need_exe=False)  # every server of ours, under any name
            found = status(client, t, env=env, home=home, platform=platform)
        except InstallError as e:  # one client's file never hides the other's checks
            found = [Check(FAIL, client, e.short)]
        out += [Check(WARN if c.status == FAIL else c.status, c.topic, c.text) for c in found]
    return out


# --------------------------------------------------------------------------- words


def describe(client: str, t: Target, changes: list[Change], *, remove: bool) -> str:
    lines = [f"{names.APP} install {client} ({TITLES[client]})"
             + (": remove" if remove else "")]
    if not remove:
        lines.append(f"  command: {t.exe}")
        lines.append(f"  data folder: {t.data_dir}; chosen by {t.data_dir_source}")
        lines.append(f"  project: {t.project}, pinned by {names.PROJECT_ENV} in this "
                     "terminal" if t.project else
                     f"  project: each folder's {names.BINDING_FILE} ({names.APP} bind)")
        if t.agent:
            lines.append(f"  agent: {t.agent}")
        if t.niche:
            lines.append(f"  department (niche): {t.niche}")
    for c in changes:
        if c.said:
            new = " (new file)" if c.before is None and c.changed else ""
            lines.append(f"{c.path}{new}:")
            lines.extend(f"  {s}" for s in c.said if s)
    if not any(c.changed for c in changes):
        lines.append("nothing to change" + ("" if remove else
                                             ": installed as this terminal would install it"))
    return "\n".join(lines)


def next_steps(client: str, t: Target, changes: list[Change], *, remove: bool,
               env: Mapping[str, str] | None = None, home: Path | None = None) -> str:
    env, home, _ = _context(env, home, None)
    out = []
    backups = [str(backup_path(c.path)) for c in changes if c.changed and c.before is not None]
    if backups:
        out.append("The files as they were: " + ", ".join(backups))
    if remove:
        out.append(f"Restart {TITLES[client]}. The memory itself stays in {t.data_dir}.")
        return "\n".join(out)
    name = "" if t.server == names.APP else f" --name {t.server}"
    if client == "claude-code":
        out.append("Restart Claude Code: a running session keeps the servers it started with. "
                   "In an interactive session Claude Code starts the server and runs the hook "
                   "once you accept the folder's trust dialog; /hooks lists the hook.")
    else:
        agents = codex_files(env, home)[0].parent / "AGENTS.md"
        out.append("Restart Codex, then open /hooks and trust the session-start hook: Codex "
                   "skips a new or changed hook until you do (never run it with "
                   "--dangerously-bypass-hook-trust for this).")
        out.append(f"Optional, for every Codex session, add to {agents}:\n"
                   "  ## Memory\n"
                   f"  Durable memory lives in the `{t.server}` MCP server. Before you write, "
                   "plan or decide, call its `context` tool; when the user corrects you or "
                   "settles a decision, `remember` it, with the reason in `body`.")
    out.append(f"Check it any time: {names.APP} install {client}{name} --check")
    return "\n".join(out)


def render_checks(checks: list[Check]) -> str:
    return "\n".join(f"{c.status:<4} {c.topic}: {c.text}" for c in checks)
