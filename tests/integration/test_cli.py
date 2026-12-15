"""The CLI as a person at a terminal uses it: the same compact text an agent reads, JSON
with --json, item numbers with --project, and every write recorded as the user's own."""

from __future__ import annotations

import json
import re

import pytest
from typer.testing import CliRunner

from mayinsa.core import service
from mayinsa.names import APP, BINDING_FILE, DATA_DIR_ENV, PROJECT_ENV
from tests.sql import fetch_all, tx
from mayinsa.interfaces.cli import app
from tests.integration.provenance import live_id, saved_on
from tests.scenarios.generators import ideas

runner = CliRunner()


@pytest.fixture(autouse=True)
def _outside_the_repository(tmp_path_factory, monkeypatch):
    """A local command reads the folder it runs in (its binding, its .env's warning):
    run each test from an empty folder, not from whatever this checkout holds."""
    monkeypatch.chdir(tmp_path_factory.mktemp("cli-cwd"))


def run(*args: str, ok: bool = True) -> str:
    result = runner.invoke(app, list(args))
    assert (result.exit_code == 0) is ok, result.output
    return result.output


def test_the_everyday_commands_speak_text_and_json(project):
    texts = [i.text for i in ideas(3, seed=95)]
    saved = run("remember", project, "idea", texts[0], "--fields", '{"impact": 4, "effort": 2}',
                "--body", "Why: asked for twice.")
    item = re.match(r"stored (#\d+) \(version id ", saved).group(1)
    run("remember", project, "idea", texts[1])
    listed = run("list", project, "--kind", "item")
    assert listed.startswith(f"Items in {project}: 2 in all, 2 on this page")
    assert f"\n{item} idea open i4 e2 0d: " in listed
    as_json = json.loads(run("list", project, "--kind", "item", "--json"))
    # (order is not asserted: an item another session touched mid-listing moves to the end)
    assert as_json["total"] == 2 and any(line.startswith(item + " ") for line in as_json["items"])
    assert "Ranked by ROI" in run("list", project, "--sort", "roi")
    assert f"{project} (integration test)" in run("list")

    assert run("update", item, "--project", project, "--status", "parked").startswith(
        f"updated {item}")
    got = run("get", item, "--project", project, "--history")
    assert got.startswith(f"{item} idea (item) parked in {project}") and "Why: asked for twice." in got
    assert "Search " in run("search", project, texts[1].split()[0])
    pack = run("context", project)
    assert pack.startswith(f"Memory pack: {project}\n")
    assert json.loads(run("context", project, "--json"))["scope"]["project"] == project

    gone = run("forget", item, "--project", project, "--reason", "done elsewhere")
    assert gone.startswith(f"forgotten {item}")
    # every write from a terminal is the user's, whatever kind of entry it is
    rows = fetch_all("SELECT DISTINCT m.origin, m.source FROM fg_memories m JOIN fg_projects p "
                     "ON p.id = m.project_id WHERE p.slug = %s", (project,))
    assert rows == [{"origin": "user", "source": "cli"}]


def test_list_without_a_project_refuses_filters_it_cannot_apply(project, tmp_path,
                                                                monkeypatch):
    """Filters without a project list the folder's bound project; in a folder bound to
    none they have nothing to apply to, and the refusal says so and how to bind one."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.delenv(PROJECT_ENV, raising=False)
    result = runner.invoke(app, ["list", "--kind", "item"])
    assert result.exit_code == 1
    assert f"--kind needs a project: no project is bound to {tmp_path}" in result.output
    assert f"{APP} bind <project>" in result.output


def test_a_bound_folder_lets_every_command_leave_the_project_out(project, tmp_path,
                                                                 monkeypatch):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "docs").mkdir()
    monkeypatch.chdir(repo / "docs")
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.delenv(PROJECT_ENV, raising=False)
    bound = run("bind", project)
    assert bound.startswith(f"bound {repo} to project {project}: {repo / BINDING_FILE}")
    saved = run("remember", ".", "idea", ideas(1, seed=96)[0].text)
    item = re.match(r"stored (#\d+)", saved).group(1)
    assert run("context").startswith(f"Memory pack: {project}\n")
    assert run("list", "--kind", "item").startswith(f"Items in {project}: 1 in all")
    assert run("get", item).startswith(f"{item} idea (item) open in {project}")
    assert run("update", item, "--status", "parked").startswith(f"updated {item}")
    assert run("forget", item).startswith(f"forgotten {item}")
    # rebinding the same folder says what it was bound to before
    other = f"{project}-two"
    assert f"to project {other} (was {project})" in run("bind", other)
    assert run("context").startswith(f"Memory pack: {other}\n")
    # a preset an existing project wasn't created with is refused, and nothing is written
    refused = runner.invoke(app, ["bind", project, "--preset", "gtm"])
    assert refused.exit_code == 1 and "InvalidInput" in refused.output
    assert run("context").startswith(f"Memory pack: {other}\n")
    # a pinned project in this shell outranks the file: bind says so
    monkeypatch.setenv(PROJECT_ENV, "pinned-elsewhere")
    assert (f"note: {PROJECT_ENV}=pinned-elsewhere is set in this shell and overrides the "
            "file" in run("bind", other))
    monkeypatch.delenv(PROJECT_ENV)
    # a folder the binding can't be written to says so, in words
    blocked = tmp_path / "blocked"
    (blocked / BINDING_FILE).mkdir(parents=True)  # a folder where the file would go
    monkeypatch.chdir(blocked)
    cant = runner.invoke(app, ["bind", "--here", project])
    assert cant.exit_code == 1 and f"can't write the binding in {blocked}" in cant.output
    assert "Traceback" not in cant.output


def test_a_mistyped_name_is_refused_at_the_terminal_as_on_mcp(project):
    """A typo must not quietly create a project or a type (a 'decison' type would be a
    note that never surfaces as a rule)."""
    before = {p["slug"] for p in service.list_projects()}
    typo = run("remember", f"{project}x", "idea", "Lands nowhere.", ok=False)
    assert "does not exist" in typo
    wrong_type = run("remember", project, "decison", "A rule under a mistyped type.", ok=False)
    assert "decison" in wrong_type and "decision" in wrong_type  # the closest one is named
    assert {p["slug"] for p in service.list_projects()} == before
    assert "decison" not in {t["slug"] for t in service.list_types(project)}
    made = run("remember", project, "spike", "Measure the cold start on Windows.",
               "--create-missing")
    assert made.startswith("stored #") and "spike" in {t["slug"] for t in service.list_types(project)}


def test_a_folder_bound_to_a_project_not_yet_created_says_how_to_create_it(tmp_path,
                                                                          monkeypatch):
    """A fresh clone of a repository that commits its binding: the project isn't in this
    store yet, and the answer says where the binding comes from and what creates it."""
    import uuid

    name = f"clone-{uuid.uuid4().hex[:8]}"
    repo = tmp_path / "clone"
    (repo / ".git").mkdir(parents=True)
    (repo / BINDING_FILE).write_text(f'project = "{name}"\n', encoding="utf-8")
    monkeypatch.chdir(repo)
    monkeypatch.delenv(PROJECT_ENV, raising=False)
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    try:
        said = run("context", ok=False)
        assert f"project '{name}' doesn't exist yet; this folder is bound to it" in said
        assert str(repo / BINDING_FILE) in said and f"{APP} bind {name}" in said
        made = run("remember", ".", "idea", "The first idea in a fresh clone.",
                   "--create-missing")
        assert made.startswith("stored #1")
        assert run("context").startswith(f"Memory pack: {name}\n")
    finally:
        with tx() as cur:
            cur.execute("DELETE FROM fg_projects WHERE slug = %s", (name,))


def test_a_folder_env_naming_a_database_is_said_to_be_ignored(project, tmp_path, monkeypatch):
    """A local command never reads the folder's .env; where that file names a database,
    the command says which store it used instead. An empty value names none."""
    work = tmp_path / "users-app"
    work.mkdir()
    monkeypatch.chdir(work)
    (work / ".env").write_text("DATABASE_URL=\nSECRET=x\n", encoding="utf-8")
    assert not run("list").startswith("note:")
    (work / ".env").write_text("export DATABASE_URL=postgresql://app:pw@db/app\n",
                               encoding="utf-8")
    note = run("list").splitlines()[0]
    assert note.startswith(f"note: {work / '.env'} names a database; local commands never "
                           "read a folder's .env and use ")
    assert "pw@" not in note


def test_bind_says_when_a_nearer_binding_still_decides(project, tmp_path, monkeypatch):
    repo = tmp_path / "nested"
    (repo / ".git").mkdir(parents=True)
    sub = repo / "sub"
    sub.mkdir()
    monkeypatch.chdir(sub)
    run("bind", "--here", project)
    out = run("bind", f"{project}-root")
    assert f"bound {repo} to project {project}-root" in out
    assert (f"note: {sub / BINDING_FILE} is nearer to {sub} and still binds it to "
            f"{project}; remove it, or run bind --here") in out


def test_a_store_named_by_a_generic_database_url_is_named_on_stderr(project, tmp_path,
                                                                    monkeypatch):
    """DATABASE_URL in a shell is often some application's: a local command that takes
    its store from it (its data folder's config.env names none) says which, and never
    prints the password."""
    import os
    from urllib.parse import urlsplit

    from mayinsa import config

    data = tmp_path / "data"
    monkeypatch.setenv(DATA_DIR_ENV, str(data))
    config.get_settings.cache_clear()
    out = run("list")
    note = out.splitlines()[0]
    assert note.startswith("note: store ") and note.endswith(
        f"(DATABASE_URL from the process environment); DATABASE_URL in {data / 'config.env'} "
        "picks the store for local commands")
    where = urlsplit(os.environ["DATABASE_URL"])
    assert not where.password or f"{where.username}:{where.password}@" not in out


def test_a_terminal_edit_is_credited_to_whoever_typed_it(project):
    """An edit from the terminal is this machine's user's (as a local MCP session's
    is), never the previous author's."""
    from mayinsa.identity import Caller, acting_as

    with acting_as(Caller(actor="user:7", client="Claude (fg-abc)")):
        theirs = service.remember(project=project, niche=None, type="idea",
                                  content=ideas(1, seed=97)[0].text)
    run("update", theirs.item, "--project", project, "--status", "parked")
    saved = run("remember", project, "idea", ideas(2, seed=97)[1].text)
    mine = re.match(r"stored (#\d+)", saved).group(1)
    rows = fetch_all("SELECT m.item_no, m.status, m.created_by, m.client FROM fg_memories m "
                     "JOIN fg_projects p ON p.id = m.project_id WHERE p.slug = %s "
                     "ORDER BY m.item_no, m.recorded_at", (project,))
    assert [(r["item_no"], r["status"], r["created_by"], r["client"]) for r in rows] == [
        (int(theirs.item[1:]), "open", "user:7", "Claude (fg-abc)"),
        (int(theirs.item[1:]), "parked", "local", "cli"),
        (int(mine[1:]), "open", "local", "cli")]


@pytest.mark.postgres_only
def test_a_local_command_on_an_unusable_postgres_says_why_and_stops(db, tmp_path,
                                                                    monkeypatch):
    """A Postgres store a local command can't use (not this service's, or not there)
    is said in words with a failing exit, never a traceback, and nothing is written."""
    from urllib.parse import urlsplit, urlunsplit

    from mayinsa import config
    from mayinsa import db as pg
    from tests.conftest import _ensure_database

    empty = urlunsplit(urlsplit(db.url)._replace(path="/fg_local_empty_test"))
    _ensure_database(empty)
    gone = "postgresql://app:s3cret-pw@nowhere.invalid:5432/nowhere_test"
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv(DATA_DIR_ENV, str(data))
    for url, expected in ((empty, f"holds no {APP} tables, and a local client never "
                                  "migrates a server's database"),
                          (gone, "postgres at nowhere.invalid:5432/nowhere_test "
                                 f"(DATABASE_URL from {data / 'config.env'}) can't be "
                                 "reached (OperationalError")):
        (data / "config.env").write_text(f"DATABASE_URL={url}\n", encoding="utf-8")
        config.get_settings.cache_clear()
        pg.close_pool()
        try:
            result = runner.invoke(app, ["remember", "acme", "idea", "Never written."])
        finally:
            pg.close_pool()
        assert result.exit_code == 1 and expected in result.output, result.output
        assert result.output.rstrip().endswith(f"(`{APP} doctor` checks the install)")
        assert "Traceback" not in result.output and "s3cret-pw" not in result.output


def test_a_server_command_whose_store_fails_says_so_in_words(monkeypatch):
    """`user`, `migrate`: the server's own commands, on a store that can't be reached."""
    from mayinsa import config
    from mayinsa import db as pg

    monkeypatch.setenv("DATABASE_URL", "postgresql://app:s3cret-pw@nowhere.invalid:5432/x_test")
    config.get_settings.cache_clear()
    pg.close_pool()
    try:
        for args in (["user", "list"], ["migrate"]):  # both answer in JSON
            result = runner.invoke(app, args)
            assert result.exit_code == 1, (args, result.output)
            said = json.loads(result.output)
            assert said["error"] == "OperationalError", args
            assert said["message"].startswith("postgres at nowhere.invalid:5432/x_test "
                                              "(DATABASE_URL from the process environment) "
                                              "can't be used ("), args
            assert "Traceback" not in result.output and "s3cret-pw" not in result.output
    finally:
        pg.close_pool()
        config.get_settings.cache_clear()


def test_errors_go_to_stderr_with_a_failing_exit(project, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # a folder bound to no project, whatever the repo holds
    result = runner.invoke(app, ["update", "#1", "--content", "x"])
    assert result.exit_code == 1 and "pass the project it belongs to" in result.output
    assert runner.invoke(app, ["remember", project, "idea", "x", "--fields", "[1]"]).exit_code == 2


def test_json_that_lost_its_quotes_to_powershell_says_how_to_write_it(project):
    """Windows PowerShell 5.1 hands '{"topic":"x"}' to a program as {topic:x} (measured
    on 5.1.26100): the refusal says so and shows the form that arrives whole."""
    lost = runner.invoke(app, ["remember", project, "idea", "x", "--metadata", "{topic:x}"])
    assert lost.exit_code == 2
    assert "Windows PowerShell 5.1 drops them" in " ".join(lost.output.split())
    other = runner.invoke(app, ["remember", project, "idea", "x", "--metadata", '{"topic":}'])
    assert other.exit_code == 2 and "PowerShell" not in other.output


def test_a_rule_saved_at_the_terminal_is_in_force(project):
    service.create_type(project, "rule", kind="rule", subject_keys=["topic"])
    out = run("remember", project, "rule", "Posts open with a question.",
              "--metadata", '{"topic": "hooks"}')
    assert "proposal" not in out
    # the pack says it is the user's, saved at the terminal
    day = saved_on(live_id(project, 1))
    assert f"\n#1 rule: Posts open with a question. [user {day} via cli]\n" in run("context", project)


def test_the_user_puts_an_agents_proposal_in_force_from_the_terminal(project):
    service.create_type(project, "rule", kind="rule", subject_keys=["topic"])
    proposal = service.remember(project=project, niche=None, type="rule", origin="agent",
                                content="Posts open with a statistic.", metadata={"topic": "hooks"})
    assert "proposal" in proposal.note
    out = run("update", proposal.item, "--project", project, "--status", "active")
    assert out.startswith(f"updated {proposal.item}"), out
    day = saved_on(live_id(project, int(proposal.item[1:])))
    assert (f"\n{proposal.item} rule: Posts open with a statistic. [user {day} via cli]\n"
            in run("context", project))
    # confirmed at the terminal, it is the user's rule now: an agent can't retire it
    attempt = service.update(proposal.item, project=project, status="retired", origin="agent")
    assert attempt.status.value == "rejected" and "the user set" in attempt.reason


def test_a_ledger_imported_at_the_terminal_reads_as_the_users(project, tmp_path):
    ledger = tmp_path / "ledger.csv"
    ledger.write_text("date,platform,claim\n2026-10-05,reddit,Brands cited by AI get 3x clicks.\n",
                      encoding="utf-8")
    out = json.loads(run("import-ledger", project, str(ledger)))
    assert out["stored"] == 1
    rows = fetch_all("SELECT m.origin, m.client FROM fg_memories m JOIN fg_projects p "
                     "ON p.id = m.project_id WHERE p.slug = %s", (project,))
    assert rows == [{"origin": "user", "client": "cli"}]
