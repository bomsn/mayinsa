"""The session-start hook: what a client runs as a session begins, again after /clear and
after compaction, and adds to the agent's context (the CLI's ``hook session-start``).

An agent that must decide to look memory up mostly doesn't (plan §4, the Salvor
evidence), so the rules in force are pushed when a session starts and every time the
client drops what the agent had read. Relevance stays with the pull tools: the pack holds
the project-wide rules and the pointers to the rest (``surfacing.session``).

A hook must never break or delay a session, whatever state the store is in: it always
exits 0 (Codex fails a hook on any other code) and prints its text, or one line saying
why there is none. It never creates or migrates the store (the memory server and every
CLI command do that as they start), never waits on a writer (reads don't, in WAL, and
the surfacing stamp skips a held lock), and the whole run has a deadline, after which it
says so and lets the session start.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
from collections.abc import Mapping
from pathlib import Path

from .. import names

# How long the hook may take before it says the memory is unavailable. A real run takes
# well under a second; only a store that can't answer (a file another program locked, a
# server that doesn't reply) reaches this.
WAIT_SECONDS = 5.0
# How long the event may take to arrive: a client writes it at once, and one that leaves
# the pipe open must not cost the pack (it is read without the event's folder).
EVENT_SECONDS = 2.0
# A SessionStart event is a few hundred bytes; past this it isn't one.
EVENT_BYTES = 1 << 20
# A one-line answer names the cause; a driver's error can run to many lines.
_CAUSE_CHARS = 300


def read_event(raw: str) -> dict:
    """The client's SessionStart JSON (``source``, ``cwd``, ...), or nothing usable: a
    hook run by hand or by a client that sends nothing still answers."""
    try:
        data = json.loads(raw) if raw.strip() else {}
    except ValueError:  # not JSON (yet: a partial read)
        return {}
    return data if isinstance(data, dict) else {}


def event_from(stdin) -> dict:
    """The event on ``stdin``, or nothing; never raises: input that breaks the parser
    (nesting past its recursion limit), a stream that fails, is no event, at once."""
    try:
        return _event_from(stdin)
    except Exception:  # noqa: BLE001 - the pack doesn't depend on the event
        return {}


def _event_from(stdin) -> dict:
    """The event on ``stdin``: read until it parses or the stream ends, never past
    ``EVENT_BYTES``; nothing when stdin is a terminal (a run by hand) or missing."""
    if stdin is None or (hasattr(stdin, "isatty") and stdin.isatty()):
        return {}
    source = getattr(stdin, "buffer", stdin)
    data = b""
    while len(data) < EVENT_BYTES:
        chunk = source.read1(65536) if hasattr(source, "read1") else source.read()
        if not chunk:
            break
        data += chunk if isinstance(chunk, bytes) else chunk.encode("utf-8")
        event = read_event(data.decode("utf-8", "replace"))
        if event:  # a whole object arrived: a client that keeps the pipe open is done
            return event
    return read_event(data[:EVENT_BYTES].decode("utf-8", "replace"))


def _field(event: Mapping, key: str) -> str | None:
    value = event.get(key)
    return value if isinstance(value, str) and value.strip() else None


def _line(text: str) -> str:
    return f"Memory ({names.APP}): {text}"


def unavailable(cause: str) -> str:
    return _line(f"unavailable at this session start ({cause}). Call context() once the "
                 f"memory server answers, or ask the user to run `{names.APP} doctor`.")


def _cause(e: BaseException) -> str:
    first = (str(e).strip().splitlines() or [""])[0]
    try:
        from ..config import get_settings
        from .paths import masked

        first = masked(get_settings().database_url, first)
    except Exception:  # noqa: BLE001 - settings that can't load have no password to hide
        pass
    said = shown(f"{type(e).__name__}: {first}" if first else type(e).__name__)
    return said if len(said) <= _CAUSE_CHARS else said[:_CAUSE_CHARS - 1] + "…"


def session_start(event: Mapping, server: str | None = None, *,
                  agent: str | None = None, niche: str | None = None) -> str:
    """The text for the agent; never raises. ``server`` names the MCP server whose tools
    reach this memory when install put it under another name than the default."""
    try:
        return _session_start(event, os.environ, server, agent=agent, niche=niche)
    except Exception as e:  # noqa: BLE001 - a hook never breaks a session
        return unavailable(_cause(e))


def _session_start(event: Mapping, env: Mapping[str, str], server: str | None = None, *,
                   agent: str | None = None, niche: str | None = None) -> str:
    from .. import identity
    from ..config import get_settings
    from ..core import render, service, taxonomy
    from ..core.errors import InvalidInput, NotFound
    from ..core.refs import GLOBAL_SLUG
    from . import binding

    agent_slug = None
    if agent is not None:
        try:
            agent_slug = taxonomy.slugify_agent(agent)
        except InvalidInput as e:
            raise InvalidInput(f"--agent {agent!r} is invalid: {e}") from e
    niche_path = None
    if niche is not None:
        try:
            niche_path = taxonomy.validate_niche_path(niche)
        except InvalidInput as e:
            raise InvalidInput(f"--niche {niche!r} is invalid: {e}") from e
    settings = get_settings()
    source = _field(event, "source")
    problem = _store_problem(settings)
    if problem:
        return problem
    bound = binding.find(_start_folder(event, env), env)
    if bound.error:
        return _line(f"{shown(bound.error)}.")
    folder = shown(_native(bound.cwd))
    caller = identity.Caller(actor=names.LOCAL_ACTOR, client=render.CLI_CLIENT,
                             agent=agent_slug, default_niche=niche_path)
    with identity.acting_as(caller):
        if bound.project is None:
            result, text = service.session(
                GLOBAL_SLUG,
                render.session_unbound(folder, source, server=server, agent=agent_slug),
                qualified=True)
            if not result.pinned and not result.meta.held_back:
                return render.session_unbound(folder, None, rules=False, server=server,
                                              agent=agent_slug)
            return text
        try:
            shown_niche = None if bound.project == GLOBAL_SLUG else niche_path
            _, text = service.session(bound.project, render.session_opening(
                bound.project, shown(_native(bound.source)) if bound.source else folder, source,
                server, agent=agent_slug, niche=shown_niche))
        except NotFound:
            from .paths import store_label

            # The store named: a store moved for the agents (the data folder in a client's
            # config) but not for this process is the usual reason, and the fix is there.
            return _line(f"this folder is bound to project {bound.project} ("
                         f"{shown(_native(bound.source or bound.cwd))}), which isn't in the store "
                         f"{shown(store_label(settings))}: `{names.APP} bind {bound.project}` "
                         "creates it there.")
    return text


def shown(text: str) -> str:
    """Text from outside (a folder, a file name, an error) as it can be printed: a lone
    surrogate (a name that isn't valid UTF-8 on Linux, or invalid UTF-16 on Windows) and a
    control character (a NUL, a line break) become escapes, so the output encodes and a
    one-line answer stays one line."""
    text = text.encode("utf-8", "backslashreplace").decode("utf-8")
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode("ascii")
                   for c in text)


def _native(path: str) -> str:
    """A path as this system writes it (the store's URL form is C:/...; a binding's is
    C:\\...)."""
    try:
        return str(Path(path))
    except (TypeError, ValueError):  # not a path (a setting's name): as given
        return path


def _start_folder(event: Mapping, env: Mapping[str, str]) -> Path | None:
    """Where the binding search starts, in the order the memory server uses, so the hook
    loads the project the agent's tools default to: ``CLAUDE_PROJECT_DIR`` (Claude
    Code's project root; the event's ``cwd`` there is wherever the agent last moved),
    else the event's ``cwd`` (Codex starts its server in the session's folder; a relative
    one is taken from this process's folder), else this process's folder (None)."""
    from ..core import hygiene

    if hygiene.given(env.get("CLAUDE_PROJECT_DIR")):
        return None  # binding.find starts there itself
    folder = _field(event, "cwd")
    # absolute: a relative folder's parents are only its own path's (Path(".") has none)
    return Path(folder).absolute() if folder else None


def _store_problem(settings) -> str | None:
    """Why the store can't be read as it stands, in one line, or None. The checks
    ``local.startup.prepare`` makes, without its lock and without migrating."""
    from .. import migrate
    from ..store import sqlite_path
    from .paths import store_label

    path = sqlite_path(settings.database_url)
    where = shown(_native(path)) if path is not None else None
    if path is not None and not Path(path).exists():
        return _line(f"no memory store yet at {where}; the memory server creates it when it "
                     f"first starts (or any `{names.APP}` command).")
    level, shipped = migrate.schema_levels()
    if path is None:
        if level == 0:
            return _line(f"{shown(store_label(settings))} holds no {names.APP} tables, so "
                         "there is nothing to load; it may be another application's database.")
        if level < shipped:
            return _line(f"{shown(store_label(settings))} is at schema level {level} and this "
                         f"release needs {shipped}; run `{names.APP} migrate` on the server.")
        return None  # a server's store: its deploy migrates it, and the schema is additive
    if level > shipped:
        return _line(f"the store {where} was upgraded by a newer release (schema level "
                     f"{level}; this one knows {shipped}): upgrade this client.")
    if level < shipped:
        return _line(f"the store {where} is at schema level {level} and this release at "
                     f"{shipped}; the memory server (or any `{names.APP}` command) upgrades "
                     "it as it starts: call context() once it answers.")
    return None


def bounded(text: str) -> str:
    """Whatever the hook prints fits ``pack.SESSION_MAX_BYTES`` with its line break and
    encodes as UTF-8: a pack is fitted already; a one-line answer can carry a long path,
    slug or error (its outside text already passed through ``shown``)."""
    from ..core import pack, render

    text = text.encode("utf-8", "backslashreplace").decode("utf-8")
    room = pack.SESSION_MAX_BYTES - 1
    if len(text.encode("utf-8")) <= room:
        return text
    if "\n" in text:
        return render.session_cut(text, None, room)
    return render.clip_bytes(text, room)


def check_now(event: Mapping, server: str | None = None, *,
              agent: str | None = None, niche: str | None = None,
              all_board: bool = False) -> str:
    """Strictly read-only coordination check for optional mid-session hooks
    (``UserPromptSubmit`` / ``PostToolUse``). Returns empty string whenever the store
    cannot be read, the folder is unbound, or nothing needs attention."""
    try:
        return _check_now(event, os.environ, server, agent=agent, niche=niche,
                          all_board=all_board)
    except Exception:  # noqa: BLE001 - optional mid-session check never adds error noise
        return ""


def _check_now(event: Mapping, env: Mapping[str, str], server: str | None = None, *,
               agent: str | None = None, niche: str | None = None,
               all_board: bool = False) -> str:
    from .. import identity
    from ..config import get_settings
    from ..core import render, service, taxonomy
    from ..core.errors import NotFound
    from ..core.refs import GLOBAL_SLUG
    from . import binding

    agent_slug = taxonomy.slugify_agent(agent) if agent is not None else None
    niche_path = taxonomy.validate_niche_path(niche) if niche is not None else None
    settings = get_settings()
    if _store_problem(settings):
        return ""
    bound = binding.find(_start_folder(event, env), env)
    if bound.error or bound.project is None or bound.project == GLOBAL_SLUG:
        return ""
    caller = identity.Caller(actor=names.LOCAL_ACTOR, client=render.CLI_CLIENT,
                             agent=agent_slug, default_niche=niche_path)
    with identity.acting_as(caller):
        try:
            return service.coordination_check(
                bound.project, niche=niche_path, all_board=all_board, server=server,
            )
        except NotFound:
            return ""


def run(server: str | None = None, *, agent: str | None = None,
        niche: str | None = None) -> None:
    """Read the event from stdin, answer within ``WAIT_SECONDS``, and write the answer to
    stdout as UTF-8 with LF line ends (a Windows text stream would add CR and re-encode
    what was measured). The process leaves at once, with 0, whenever something still
    waits (past the deadline, or a reader blocked on a stdin the client left open: at
    interpreter exit a thread holding stdin can abort Python) or the write failed (Python
    would retry the flush at exit and end with code 120)."""
    # The agent reads stdout; nobody reads a hook's stderr on success, and bookkeeping
    # warnings (a read-only store can't stamp what it showed) would print tracebacks
    # there at every session start.
    logging.getLogger(names.APP).setLevel(logging.ERROR)
    got: list[dict] = []
    answer: list[str] = []
    reader = threading.Thread(target=lambda: got.append(event_from(sys.stdin)),
                              name=f"{names.APP}-hook-event", daemon=True)

    def work() -> None:
        try:
            reader.start()
            reader.join(EVENT_SECONDS)
            answer.append(session_start(got[0] if got else {}, server,
                                        agent=agent, niche=niche))
        except BaseException as e:  # noqa: BLE001 - said as what it was, not as a timeout
            answer.append(unavailable(_cause(e)))

    worker = threading.Thread(target=work, name=f"{names.APP}-hook", daemon=True)
    worker.start()
    worker.join(WAIT_SECONDS)
    try:
        text = answer[0] if answer else unavailable(
            f"the store didn't answer within {WAIT_SECONDS:g} s")
        data = bounded(text).encode("utf-8") + b"\n"
    except Exception:  # noqa: BLE001 - never expected; still a line, never a traceback
        data = unavailable("the answer couldn't be written").encode("utf-8") + b"\n"
    clean = True
    try:
        out = getattr(sys.stdout, "buffer", None)
        if out is not None:  # a client that closed our stdout reads nothing either way
            out.write(data)
            out.flush()
    except Exception:  # noqa: BLE001 - a closed or broken pipe: nothing more to say to it
        clean = False
    if not clean or worker.is_alive() or reader.is_alive():
        os._exit(0)


def format_check_output(text: str, event: Mapping | None = None) -> str:
    """Format ``check_now`` text for the triggering hook event within ``SESSION_MAX_BYTES``.

    Claude Code and Codex inject plain exit-0 stdout on ``UserPromptSubmit`` (and
    ``SessionStart``), whereas ``PostToolUse`` ignores plain stdout and requires
    ``hookSpecificOutput.additionalContext`` JSON.
    """
    from ..core import pack

    if not text:
        return ""
    room = pack.SESSION_MAX_BYTES - 1
    if isinstance(event, Mapping) and event.get("hook_event_name") == "PostToolUse":
        def _wrap(body: str) -> str:
            return json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PostToolUse",
                        "additionalContext": body,
                    }
                },
                ensure_ascii=False,
            )

        body = bounded(text)
        payload = _wrap(body)
        if len(payload.encode("utf-8")) <= room:
            return payload
        # Shrink body to fit serialized JSON overhead (escaped quotes/newlines + envelope).
        from ..core import render

        budget = max(room - (len(payload.encode("utf-8")) - len(body.encode("utf-8"))) - 16, 1)
        while budget > 1:
            candidate = render.session_cut(body, None, budget) if "\n" in body else render.clip_bytes(body, budget)
            payload = _wrap(candidate)
            if len(payload.encode("utf-8")) <= room:
                return payload
            budget -= max(64, (len(payload.encode("utf-8")) - room) * 2)
        return _wrap(render.clip_bytes(body, 1))
    return bounded(text)


def run_check(server: str | None = None, *, agent: str | None = None,
              niche: str | None = None, all_board: bool = False) -> None:
    """Run ``check_now`` under the same ``WAIT_SECONDS`` deadline and exit-0 discipline
    as ``run``, emitting zero bytes when nothing needs attention."""
    logging.getLogger(names.APP).setLevel(logging.ERROR)
    got: list[dict] = []
    answer: list[str] = []
    reader = threading.Thread(target=lambda: got.append(event_from(sys.stdin)),
                              name=f"{names.APP}-hook-check-event", daemon=True)

    def work() -> None:
        try:
            reader.start()
            reader.join(EVENT_SECONDS)
            event = got[0] if got else {}
            text = check_now(event, server, agent=agent, niche=niche, all_board=all_board)
            answer.append(format_check_output(text, event))
        except BaseException:  # noqa: BLE001 - never break a user prompt or tool turn
            answer.append("")

    worker = threading.Thread(target=work, name=f"{names.APP}-hook-check", daemon=True)
    worker.start()
    worker.join(WAIT_SECONDS)
    rendered = answer[0] if answer else ""
    clean = True
    if rendered:
        try:
            data = rendered.encode("utf-8") + b"\n"
            out = getattr(sys.stdout, "buffer", None)
            if out is not None:
                out.write(data)
                out.flush()
        except Exception:  # noqa: BLE001 - closed/broken pipe
            clean = False
    if not clean or worker.is_alive() or reader.is_alive():
        os._exit(0)
