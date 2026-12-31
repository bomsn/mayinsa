"""`hook session-start` as a client runs it: its own process, the client's
SessionStart JSON on stdin, its stdout added to the agent's context. Whatever the state
of the folder or the store, it exits 0 (Codex fails a hook on any other code), prints
plain text that starts with a letter and fits both clients' caps, and never creates,
migrates or waits on the store."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from mayinsa import migrate_sqlite
from mayinsa.core import pack, service
from mayinsa.identity import Caller, acting_as
from mayinsa.names import APP, BINDING_FILE, DATA_DIR_ENV, PROJECT_ENV

HOOK = [sys.executable, "-m", "mayinsa.interfaces.cli", "hook", "session-start"]
SOURCES = ("startup", "resume", "clear", "compact", "fork")


def _env(data: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items()
           if k not in ("DATABASE_URL", PROJECT_ENV, "CLAUDE_PROJECT_DIR",
                        "PYTHONIOENCODING", "PYTHONUTF8")}
    return {**env, DATA_DIR_ENV: str(data), **extra}


def _hook(env: dict[str, str], cwd: Path, stdin: bytes) -> tuple[str, float]:
    started = time.monotonic()
    r = subprocess.run(HOOK, input=stdin, env=env, cwd=cwd, capture_output=True, timeout=60)
    took = time.monotonic() - started
    out = r.stdout
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")
    assert b"\r" not in out and len(out) <= pack.SESSION_MAX_BYTES  # its line break included
    text = out.decode("utf-8")  # strict: the bytes are UTF-8 whatever the console
    assert text.endswith("\n") and text[:1].isalpha(), text[:200]
    assert len(text) <= 10_000 and -(-len(out) // 4) <= 2_500  # Claude Code; Codex
    return text[:-1], took


def _event(source: str | None = "startup", cwd: Path | None = None) -> bytes:
    data = {"session_id": "s1", "hook_event_name": "SessionStart", "transcript_path": None}
    if source is not None:
        data["source"] = source
    if cwd is not None:
        data["cwd"] = str(cwd)
    return json.dumps(data).encode()


def _seed(project: str, rules: list[str]) -> None:
    with acting_as(Caller(actor="local", client="cli")):
        service.create_project(project, None, None, None)
        for i, text in enumerate(rules):
            service.remember(project=project, niche=None, type="decision", content=text,
                             metadata={"topic": f"t{i}"}, create_missing=True, origin="user")


def _accounted(text: str, project: str) -> int:
    """How many rules the text answers for: in full, by title, and in its count of the rest."""
    full = {int(n) for n in re.findall(r"^#(\d+) decision: ", text, flags=re.M)}
    titled = {int(n) for n in re.findall(r"^#(\d+): ", text, flags=re.M)}
    [rest] = re.findall(rf'^(\d+) more apply: call context\(project="{project}"\) before you '
                        r"start\.$", text, flags=re.M)
    assert full and titled and not full & titled
    return len(full) + len(titled) + int(rest)


def _repo(tmp_path: Path, project: str) -> Path:
    repo = tmp_path / "their repo é"
    (repo / ".git").mkdir(parents=True)
    (repo / BINDING_FILE).write_text(f'project = "{project}"\n', encoding="utf-8")
    deep = repo / "src" / "deep"
    deep.mkdir(parents=True)
    return deep


def test_every_source_loads_the_bound_projects_rules_on_either_store(db, tmp_path):
    project = f"hook-{uuid.uuid4().hex[:8]}"
    _seed(project, [f"Decision {i}: ship the café menu in 日本語 by Friday." for i in range(4)])
    deep = _repo(tmp_path, project)
    env = _env(tmp_path / "data", DATABASE_URL=db.url)
    seen = {}
    for source in SOURCES:
        text, _ = _hook(env, deep, _event(source, deep))
        seen[source] = text
        first = text.split("\n", 1)[0]
        assert first.startswith(f"Memory ({APP}) for project {project}, bound by "
                                f"{deep.parents[1] / BINDING_FILE}, loaded ")
        assert f'call context(project="{project}", area=<path>' in first
        assert "\nRules in force (" in text  # the shared store's global rules come too
        assert [line.split(" ", 1)[0] for line in text.splitlines()
                if line.startswith("#")] == ["#4", "#3", "#2", "#1"]
        assert "#3 decision: Decision 2: ship the café menu in 日本語 by Friday. [user " in text
    assert "loaded again after /clear" in seen["clear"]
    assert "loaded again after the conversation was compacted" in seen["compact"]
    # only the opening line says why it is loaded now: the rules are the same every time
    bodies = {t.split("\n", 1)[1] for t in seen.values()}
    assert len(bodies) == 1


def test_a_missing_or_broken_event_still_gets_the_pack(db, tmp_path):
    project = f"hook-{uuid.uuid4().hex[:8]}"
    _seed(project, ["Decision: weekly releases on Tuesday."])
    deep = _repo(tmp_path, project)
    env = _env(tmp_path / "data", DATABASE_URL=db.url)
    full, _ = _hook(env, deep, _event("startup", deep))
    for stdin in (b"", b"not json {", b"[1, 2]", b"\xff\xfe\x00",
                  json.dumps({"session_id": "s", "cwd": str(deep)}).encode()):  # no source
        assert _hook(env, deep, stdin)[0] == full, stdin


def test_the_events_folder_finds_the_binding_and_a_named_project_wins(db, tmp_path):
    """Codex names the session's folder on stdin; the hook process may run elsewhere."""
    project = f"hook-{uuid.uuid4().hex[:8]}"
    _seed(project, ["Decision: the folder in the event decides."])
    deep = _repo(tmp_path, project)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    env = _env(tmp_path / "data", DATABASE_URL=db.url)
    text, _ = _hook(env, elsewhere, _event("startup", deep))
    assert f"for project {project}, bound by" in text
    text, _ = _hook({**env, PROJECT_ENV: project}, elsewhere, _event("startup", elsewhere))
    assert f"for project {project}, bound by {PROJECT_ENV}, loaded" in text


def test_the_project_is_the_one_the_memory_server_would_use(db, tmp_path):
    """Claude Code sets CLAUDE_PROJECT_DIR for the session and for its MCP server, and its
    event cwd follows the agent around; the server binds from CLAUDE_PROJECT_DIR, so the
    hook does too."""
    acme, beta = (f"hook-{uuid.uuid4().hex[:8]}" for _ in range(2))
    _seed(acme, ["Decision: acme ships on Fridays."])
    _seed(beta, ["Decision: beta ships on Mondays."])
    root_a, root_b = tmp_path / "a", tmp_path / "b"
    for folder, project in ((root_a, acme), (root_b, beta)):
        (folder / ".git").mkdir(parents=True)
        (folder / BINDING_FILE).write_text(f'project = "{project}"\n', encoding="utf-8")
    nested = root_a / "vendor" / "lib"
    (nested / ".git").mkdir(parents=True)  # a nested repository, bound to nothing
    env = _env(tmp_path / "data", DATABASE_URL=db.url, CLAUDE_PROJECT_DIR=str(root_a))
    for cwd in (root_b, nested):
        text, _ = _hook(env, cwd, _event("compact", cwd))
        assert text.startswith(f"Memory ({APP}) for project {acme}, bound by "), cwd
        assert "acme ships on Fridays" in text


def test_folder_names_that_dont_encode_still_get_their_rules(db, tmp_path):
    """A folder name with a lone surrogate (invalid UTF-16 on Windows, a non-UTF-8 name on
    Linux) is encoded, and a NUL never reaches the agent."""
    project = f"hook-{uuid.uuid4().hex[:8]}"
    _seed(project, ["Decision: odd folder names still get the pack."])
    odd = tmp_path / "sur\udc80dir"
    (odd / ".git").mkdir(parents=True)
    (odd / BINDING_FILE).write_text(f'project = "{project}"\n', encoding="utf-8")
    env = _env(tmp_path / "data", DATABASE_URL=db.url)
    text, _ = _hook(env, tmp_path, _event("startup", odd))  # json carries it escaped
    assert "odd folder names still get the pack" in text
    assert "sur\\udc80dir" in text.split("\n", 1)[0]  # shown escaped, never raw
    # a NUL in the event's folder names no file (the search goes on up from where the
    # hook runs) and is never printed raw; a relative folder is taken from the hook's own
    # (from a subfolder, "." must reach the binding above it)
    sub = odd / "src"
    sub.mkdir()
    text, _ = _hook(env, sub, _event("startup", Path("bad\x00dir")))
    assert "odd folder names still get the pack" in text and "\x00" not in text
    text, _ = _hook(env, sub, _event("startup", Path(".")))
    assert "odd folder names still get the pack" in text


def test_a_read_only_store_still_gives_its_rules_and_says_nothing_on_stderr(tmp_path):
    import stat

    data = tmp_path / "data"
    work = tmp_path / "w"
    work.mkdir()
    env = _env(data)
    assert subprocess.run([*HOOK[:-2], "bind", "ro", "--here"], env=env, cwd=work,
                          capture_output=True, timeout=60).returncode == 0
    assert subprocess.run([*HOOK[:-2], "remember", ".", "decision", "Read-only still reads.",
                           "--metadata", '{"topic": "ro"}'], env=env, cwd=work,
                          capture_output=True, timeout=60).returncode == 0
    store = data / "memory.db"
    os.chmod(store, stat.S_IREAD)
    try:
        r = subprocess.run(HOOK, input=_event("startup", work), env=env, cwd=work,
                           capture_output=True, timeout=60)
    finally:
        os.chmod(store, stat.S_IREAD | stat.S_IWRITE)
    assert r.returncode == 0 and b"Read-only still reads." in r.stdout
    assert r.stderr == b""  # the stamp it can't write is bookkeeping, not the agent's


def test_an_unbound_folder_with_no_global_rules_is_one_line(tmp_path):
    data = tmp_path / "data"
    made = tmp_path / "made"
    made.mkdir()
    r = subprocess.run([*HOOK[:-2], "list"], env=_env(data), cwd=made, capture_output=True,
                       timeout=60)  # a CLI command creates the store
    assert r.returncode == 0, r.stderr
    work = tmp_path / "scratch"
    (work / ".git").mkdir(parents=True)
    text, _ = _hook(_env(data), work, _event("startup", work))
    assert text == (f"No {APP} memory project is bound to {work}: `{APP} bind "
                    f"<project>` binds it (or {PROJECT_ENV}, set when running `{APP} "
                    "install`, pins one project for every folder); the user "
                    "has no cross-project rules in force yet.")


def test_an_unbound_folder_gets_the_users_global_rules(db, tmp_path):
    marker = f"global marker {uuid.uuid4().hex[:8]}: answer in plain words."
    with acting_as(Caller(actor="local", client="cli")):
        saved = service.remember(project="global", niche=None, type="preference",
                                 content=marker, metadata={"aspect": marker[:20]},
                                 origin="user")
    work = tmp_path / "scratch"
    (work / ".git").mkdir(parents=True)
    try:
        text, _ = _hook(_env(tmp_path / "data", DATABASE_URL=db.url), work,
                        _event("startup", work))
    finally:  # the global project is every test's: leave no rule of this one in it
        service.forget(saved.id, reason="test cleanup")
    assert text.startswith(f"No {APP} memory project is bound to {work}: `{APP} bind "
                           "<project>` binds it")
    # qualified: the session has no project, so a bare #n would name nothing
    line = next(x for x in text.splitlines() if marker in x)
    assert line.startswith("global#") and " preference: " in line


def test_a_binding_that_names_nothing_usable_is_one_line(db, tmp_path):
    env = _env(tmp_path / "data", DATABASE_URL=db.url)
    work = tmp_path / "w"
    (work / ".git").mkdir(parents=True)
    text, _ = _hook({**env, PROJECT_ENV: "no-such-project-x"}, work, _event())
    # the store is named with what chose it: a store moved for the agents but not for
    # this process is the usual cause
    assert text.startswith(f"Memory ({APP}): this folder is bound to project "
                           f"no-such-project-x ({PROJECT_ENV}), which isn't in the store ")
    assert text.endswith(f" (DATABASE_URL from the process environment): `{APP} bind "
                         "no-such-project-x` creates it there.")
    store = "postgres at 127.0.0.1" if db.name == "postgres" else db.url.removeprefix("sqlite:///")
    assert store in text
    (work / BINDING_FILE).write_text("project = [\n", encoding="utf-8")
    text, _ = _hook(env, work, _event("startup", work))
    assert text.startswith(f"Memory ({APP}): {work / BINDING_FILE} can't be read as "
                           "TOML: ")
    assert "\n" not in text


def test_stores_it_cant_read_as_they_stand_are_one_line_and_left_untouched(tmp_path):
    work = tmp_path / "w"
    work.mkdir()
    fresh = tmp_path / "fresh"
    text, _ = _hook(_env(fresh), work, _event())
    assert text == (f"Memory ({APP}): no memory store yet at {fresh / 'memory.db'}; the "
                    f"memory server creates it when it first starts (or any `{APP}` "
                    "command).")  # the path as this system writes it
    assert not fresh.exists()  # not even the data dir

    older = tmp_path / "older"
    older.mkdir()
    sqlite3.connect(older / "memory.db").close()
    before = (older / "memory.db").read_bytes()
    text, _ = _hook(_env(older), work, _event())
    level = migrate_sqlite.shipped_level()
    assert f"is at schema level 0 and this release at {level}; the memory server (or any " in text
    assert (older / "memory.db").read_bytes() == before  # never migrated by the hook

    newer = tmp_path / "newer"
    newer.mkdir()
    c = sqlite3.connect(newer / "memory.db")
    c.execute("PRAGMA user_version = 99")
    c.commit()
    c.close()
    before = (newer / "memory.db").read_bytes()
    text, _ = _hook(_env(newer), work, _event())
    assert text.endswith(f"(schema level 99; this one knows {level}): upgrade this client, or "
                         "use the release that made it.")
    assert (newer / "memory.db").read_bytes() == before


def test_a_store_that_cant_answer_costs_the_session_seconds_not_minutes(tmp_path):
    data = tmp_path / "data"
    env = _env(data)
    work = tmp_path / "w"
    work.mkdir()
    made = subprocess.run([*HOOK[:-2], "bind", "held", "--here"], env=env, cwd=work,
                          capture_output=True, timeout=60)
    assert made.returncode == 0, made.stderr
    holder = sqlite3.connect(data / "memory.db", isolation_level=None,
                             check_same_thread=False)
    holder.execute("PRAGMA locking_mode = EXCLUSIVE")
    holder.execute("BEGIN EXCLUSIVE")
    release = threading.Timer(30, lambda: holder.interrupt())  # a broken wait still ends
    release.start()
    try:
        text, took = _hook(env, work, _event("startup", work))
    finally:
        release.cancel()
        holder.execute("ROLLBACK")
        holder.close()
    assert text == (f"Memory ({APP}): unavailable at this session start (the store didn't "
                    "answer within 5 s). Call context() once the memory server answers, or ask "
                    f"the user to run `{APP} doctor`.")
    assert took < 15


def test_a_store_it_cant_use_is_one_line_and_exit_0(tmp_path):
    """A failure raised anywhere in the run (here: settings that refuse the store URL) is
    its one line, no password, never a traceback or another exit code. (A server that
    doesn't answer is the deadline's: a refused connection on Windows outlasts it.)"""
    work = tmp_path / "w"
    work.mkdir()
    env = _env(tmp_path / "data", DATABASE_URL="mysql://app:s3cret-pw@db.example/x",
               **{PROJECT_ENV: "anything"})
    text, _ = _hook(env, work, _event())
    assert text.startswith(f"Memory ({APP}): unavailable at this session start "
                           "(SettingsError: DATABASE_URL names a mysql database")
    assert "s3cret-pw" not in text and "Traceback" not in text and "\n" not in text


def test_every_answer_fits_however_long_what_it_names(tmp_path):
    """A one-line answer carries a slug, a path or an error, and any of them may be long."""
    work = tmp_path / "w"
    work.mkdir()
    data = tmp_path / "data"
    subprocess.run([*HOOK[:-2], "list"], env=_env(data), cwd=work, capture_output=True,
                   timeout=60)
    for project in ("a" * 12_000, "é" * 4_000, "!" * 12_000):
        text, _ = _hook(_env(data, **{PROJECT_ENV: project}), work, _event())
        assert text.startswith(f"Memory ({APP}): "), text[:80]  # _hook checks the size


def test_an_event_it_cant_read_still_gets_the_pack_and_never_a_false_cause(db, tmp_path):
    """Input that breaks the JSON parser, or no stdin at all, is no event: the pack still
    comes, not "the store didn't answer"."""
    project = f"hook-{uuid.uuid4().hex[:8]}"
    _seed(project, ["Decision: weekly releases on Tuesday."])
    deep = _repo(tmp_path, project)
    env = _env(tmp_path / "data", DATABASE_URL=db.url)
    for stdin in (b"[" * 200_000, b'{"a":' * 200_000):
        text, took = _hook(env, deep, stdin)
        # "at once" is test_session_pack's (event_from on these bytes); here: the pack
        assert "Decision: weekly releases on Tuesday." in text and took < 15
    r = subprocess.run(HOOK, stdin=subprocess.DEVNULL, env=env, cwd=deep, capture_output=True,
                       timeout=60)
    assert r.returncode == 0 and b"weekly releases on Tuesday" in r.stdout


def test_a_client_that_keeps_stdin_open_still_gets_the_pack_for_its_folder(db, tmp_path):
    project = f"hook-{uuid.uuid4().hex[:8]}"
    _seed(project, ["Decision: the open pipe still gets its pack."])
    deep = _repo(tmp_path, project)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    proc = subprocess.Popen(HOOK, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env=_env(tmp_path / "data",
                                                             DATABASE_URL=db.url),
                            cwd=elsewhere)
    try:
        started = time.monotonic()
        proc.stdin.write(_event("startup", deep))  # the event, then the pipe left open
        proc.stdin.flush()
        out = proc.stdout.read()
        proc.wait(30)
        took = time.monotonic() - started
    finally:
        proc.stdin.close()
        proc.kill() if proc.poll() is None else None
    assert proc.returncode == 0 and took < 15
    # the event's folder decided: read to its end, it would have been no event, and the
    # hook's own folder is bound to nothing
    assert b"the open pipe still gets its pack" in out


def test_a_client_that_sends_nothing_and_keeps_stdin_open_still_exits_0(db, tmp_path):
    """The event reader is then still blocked on stdin when the answer is written; at
    interpreter exit a thread holding stdin can abort Python, so the hook leaves at once."""
    project = f"hook-{uuid.uuid4().hex[:8]}"
    _seed(project, ["Decision: silence on stdin still gets the pack."])
    deep = _repo(tmp_path, project)
    env = _env(tmp_path / "data", DATABASE_URL=db.url)
    for _ in range(3):
        proc = subprocess.Popen(HOOK, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=env, cwd=deep)
        try:
            out = proc.stdout.read()
            assert proc.wait(30) == 0, proc.stderr.read().decode("utf-8", "replace")
        finally:
            proc.stdin.close()
            proc.kill() if proc.poll() is None else None
        assert b"silence on stdin still gets the pack" in out
        assert proc.stderr.read() == b""


def test_a_reader_that_goes_away_still_leaves_exit_0(db, tmp_path):
    """A client that stops reading (a closed pipe) gets nothing, and the hook still exits
    0: Python would otherwise end with 120 when the flush at exit fails."""
    project = f"hook-{uuid.uuid4().hex[:8]}"
    _seed(project, [f"Decision {i}: {'a long rule to fill the pipe ' * 8}" for i in range(30)])
    deep = _repo(tmp_path, project)
    proc = subprocess.Popen(HOOK, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            env=_env(tmp_path / "data", DATABASE_URL=db.url), cwd=deep)
    proc.stdout.close()
    proc.stdin.write(_event("startup", deep))
    proc.stdin.close()
    assert proc.wait(30) == 0, proc.stderr.read().decode("utf-8", "replace")


def test_records_and_matches_stay_with_context(db, tmp_path):
    """The session pack is the rules and the pointers: what was recently recorded
    depends on the area and the task, so the agent pulls it with context()."""
    project = f"hook-{uuid.uuid4().hex[:8]}"
    _seed(project, ["Decision: weekly releases on Tuesday."])
    record = f"Shipped the beta to {uuid.uuid4().hex[:6]} customers on Monday."
    with acting_as(Caller(actor="local", client="cli")):
        service.remember(project=project, niche=None, type="progress", content=record,
                         create_missing=True)
    deep = _repo(tmp_path, project)
    text, _ = _hook(_env(tmp_path / "data", DATABASE_URL=db.url), deep,
                    _event("startup", deep))
    assert "Decision: weekly releases on Tuesday." in text
    assert record not in text and "Recent progress" not in text
    assert "were trimmed to fit the budget" not in text  # nothing was trimmed: none was read
    assert "progress (record, 1)" in text  # the catalog still says it exists


def test_a_rulebook_bigger_than_any_hook_cap_still_fits_and_counts_every_rule(db, tmp_path):
    project = f"hook-{uuid.uuid4().hex[:8]}"
    words = "Résumé naïve 日本語の規則, keep every figure exact and cite the source, "
    _seed(project, [f"Rule {i}: {words * 3}item {i}." for i in range(70)])
    deep = _repo(tmp_path, project)
    text, _ = _hook(_env(tmp_path / "data", DATABASE_URL=db.url), deep,
                    _event("compact", deep))
    assert _accounted(text, project) == 70


def test_a_store_that_may_only_be_read_still_gives_its_rules(tmp_path):
    data, work = tmp_path / "data", tmp_path / "w"
    work.mkdir()
    env = _env(data)
    for said in (["bind", "readonly", "--here"],
                 ["remember", ".", "decision", "This rule stays visible."]):
        subprocess.run([*HOOK[:-2], *said], env=env, cwd=work, capture_output=True, timeout=60,
                       check=True)
    store = data / "memory.db"
    os.chmod(store, stat.S_IREAD)
    try:
        r = subprocess.run(HOOK, input=_event("startup", work), env=env, cwd=work,
                           capture_output=True, timeout=60)
    finally:
        os.chmod(store, stat.S_IREAD | stat.S_IWRITE)
    assert (r.returncode, r.stderr) == (0, b"")
    assert "This rule stays visible." in r.stdout.decode("utf-8")
