"""CLI interface. Everything the service does is reachable here with no UI.

Thin shell over core.service. The everyday commands (context, remember,
update, forget, list, search, get) print the same compact text an agent reads over MCP;
``--json`` prints the structured result for scripts. The rest print JSON. Whoever types a
CLI command is the user, so every write here is the user's own (origin=user).

The everyday commands run as a local client (``config.enter_local_mode``): the store
and settings in this machine's data directory, never the current folder's ``.env``, the
store prepared before the first call, and ``.`` (or, for ``context``, no project) means
the project this folder is bound to. ``serve``, ``migrate`` and ``user`` are the
server's own commands and read the server's settings as they always did.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
from typing import Any

import typer
from pydantic import BaseModel

from .. import config, extras
from ..config import get_settings
from ..identity import Caller, acting_as
from ..core import render, service
from ..core.errors import InvalidInput, MemError
from ..local import binding as _binding
from ..names import APP as CLI_NAME
from ..names import CONFIG_FILE, DATA_DIR_ENV, LOCAL_ACTOR, PROJECT_ENV, release

class _Literal(typer.Typer):
    """The command line as given. On Windows Click otherwise expands $VARS, ~ and
    wildcards in every argument, as a Unix shell would: memory text naming `$HOME` or
    `*.py` changed on the way in, and a `--data-dir` a client passes ours (from install)
    became another folder than the terminal's, which reads it unexpanded."""

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("windows_expand_args", False)
        return super().__call__(*args, **kwargs)


app = _Literal(help=f"{CLI_NAME}: push-first memory service", no_args_is_help=True)

# The client a CLI write records, so a pack shows it came from the user's own terminal.
CLIENT = render.CLI_CLIENT


def _settings_file(settings: config.Settings) -> str:
    """The file a local client's settings are written in (the data folder's config.env),
    named the way a person can find it."""
    return settings.own_env_path or f"{CONFIG_FILE} in the data folder"

# Commands that administer a server: they keep the server's settings (./.env, the
# parent fallback) and never prepare a local store.
_SERVER_COMMANDS = {"serve", "migrate", "user"}


@app.callback()
def _mode(ctx: typer.Context) -> None:
    global _prepared
    _prepared = False  # once per command: its notes and checks belong to that command
    _utf8_output()
    if ctx.invoked_subcommand not in _SERVER_COMMANDS:
        config.enter_local_mode()


def _utf8_output() -> None:
    """Memory holds any language. Piped on Windows, Python's streams default to the
    ANSI code page and fail on the first character outside it (an agent reads the CLI
    through a pipe); a console already speaks UTF-8."""
    for stream in (sys.stdout, sys.stderr):
        encoding = (getattr(stream, "encoding", None) or "").lower().replace("-", "")
        if encoding != "utf8" and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


_prepared = False


def _ready(as_json: bool = False) -> None:
    """The store is made ready before the first call (``local.startup.prepare``): a
    local SQLite file is brought up to this build (both migration stages, under the
    start lock every local client takes); a Postgres store is checked (reachable, holds
    this service's tables, at a compatible level). Either way a store that can't be
    used is said in words (JSON with --json) and stops the command, never a traceback."""
    global _prepared
    if _prepared:
        return
    try:
        settings = get_settings()
    except config.SettingsError as e:
        if as_json:
            typer.echo(json.dumps({"error": "SettingsError", "message": str(e)}))
        else:
            typer.echo(f"SettingsError: {e} (`{CLI_NAME} doctor` checks the install)", err=True)
        raise typer.Exit(code=1) from e
    for problem in settings.problems:
        typer.echo(f"note: {problem}", err=True)
    if settings.local:
        from ..local.paths import ignored_folder_database, store_label

        # say which store this command uses wherever another one was plausibly meant
        if settings.store_from_environment:
            typer.echo(f"note: store {store_label(settings)}; DATABASE_URL in "
                       f"{_settings_file(settings)} picks the store for local commands",
                       err=True)
        ignored = ignored_folder_database(settings)
        if ignored is not None:
            typer.echo(f"note: {ignored} names a database; local commands never read a "
                       f"folder's .env and use {store_label(settings)} (DATABASE_URL in "
                       f"{_settings_file(settings)} picks the store)", err=True)
        from pathlib import Path

        from ..local.paths import local_warnings
        from ..store import sqlite_path

        file = sqlite_path(settings.database_url)
        for warning in local_warnings(Path(file)) if file else []:  # a synced or network place
            typer.echo(f"warning: {file}: {warning}", err=True)
        from ..local import startup

        try:
            done = startup.prepare(on_wait=lambda said: typer.echo(said, err=True))
        except Exception as e:  # noqa: BLE001 - a start that can't prepare says why, and stops
            if as_json:
                typer.echo(json.dumps({"error": type(e).__name__, "message": str(e)}))
            else:
                typer.echo(f"{type(e).__name__}: {e} (`{CLI_NAME} doctor` checks the install)",
                           err=True)
            raise typer.Exit(code=1) from e
        for line in done.problems:
            typer.echo(f"note: {line}", err=True)
    _prepared = True


def _call(fn, *args, **kwargs) -> Any:
    _ready()
    # whoever types a command is this machine's user, as a local MCP session's caller
    with acting_as(Caller(actor=LOCAL_ACTOR, client=CLIENT)):
        return fn(*args, **kwargs)


def _show_as(as_json: bool, agent: str | None, render_fn, fn, *args, **kwargs) -> Any:
    """Run ``fn`` under the CLI caller with an optional explicit ``--agent`` handle."""
    from ..core import taxonomy

    agent_slug = None
    if agent is not None:
        try:
            agent_slug = taxonomy.slugify_agent(agent)
        except MemError as e:
            raise _fail(e, as_json) from e

    def run_as():
        with acting_as(Caller(actor=LOCAL_ACTOR, client=CLIENT, agent=agent_slug)):
            return fn(*args, **kwargs)

    return _show(as_json, render_fn, run_as)


def _fail(e: MemError, as_json: bool) -> typer.Exit:
    """A refusal as the command's output says it: JSON with --json, else on stderr."""
    if as_json:
        typer.echo(json.dumps({"error": type(e).__name__, "message": str(e)}))
    else:
        typer.echo(f"{type(e).__name__}: {e}", err=True)
    return typer.Exit(code=1)


def _bound(project: str | None, as_json: bool = False, *, creating: bool = False) -> str:
    """The project a command names, else (None or ".") the folder's bound one, which
    must exist unless the command may create it (``creating``)."""
    try:
        bound = _binding.find()
        slug = _binding.project(bound, project)
        if not creating:
            _ready(as_json=as_json)  # the store, to look the bound project up
            _binding.bound_exists(bound, project, slug)
        return slug
    except MemError as e:
        raise _fail(e, as_json) from e


def _scoped(project: str | None, item_refs: list[str | None],
            as_json: bool = False) -> tuple[str | None, list[str | None]]:
    """``(project, references)`` with the folder's binding (``binding.scope_refs``)."""
    try:
        return _binding.scope_refs(_binding.find(), project, item_refs)
    except MemError as e:
        raise _fail(e, as_json) from e


def _out(obj: Any) -> None:
    if isinstance(obj, BaseModel):
        obj = obj.model_dump()
    typer.echo(json.dumps(obj, indent=2, default=str))


def _store_failure(e: BaseException) -> bool:
    """A store that can't be used (unreachable, refusing the role, locked past the wait):
    a driver's OperationalError or InterfaceError. A programming or integrity error is
    a bug, and keeps its traceback."""
    if type(e).__module__.split(".")[0] not in ("psycopg", "sqlite3"):
        return False
    return any(c.__name__ in ("OperationalError", "InterfaceError") for c in type(e).__mro__)


@contextlib.contextmanager
def _store_errors_said(as_json: bool = False):
    """A store that fails mid-command is said in words (JSON with --json), the store
    named and its password masked, and the command stops."""
    try:
        yield
    except Exception as e:
        if not _store_failure(e):
            raise
        from ..local.paths import masked, store_label

        settings = get_settings()
        detail = masked(settings.database_url, str(e).strip().splitlines()[0] if str(e) else "")
        message = f"{store_label(settings)} can't be used ({detail})"
        if as_json:
            typer.echo(json.dumps({"error": type(e).__name__, "message": message}))
        else:
            typer.echo(f"{type(e).__name__}: {message}", err=True)
        raise typer.Exit(code=1) from e


def _guard(fn, *args, **kwargs) -> Any:
    try:
        with _store_errors_said(as_json=True):
            _ready(as_json=True)
            result = _call(fn, *args, **kwargs)
            _out(result)
            return result
    except (MemError, extras.MissingExtra) as e:
        typer.echo(json.dumps({"error": type(e).__name__, "message": str(e)}))
        raise typer.Exit(code=1) from e


def _show(as_json: bool, render_fn, fn, *args, **kwargs) -> Any:
    """Text by default (what an agent reads), the structured result with --json. The
    result is returned, for a command whose exit status depends on it."""
    if as_json:
        return _guard(fn, *args, **kwargs)
    try:
        with _store_errors_said():
            result = _call(fn, *args, **kwargs)
            typer.echo(render_fn(result))
            return result
    except (MemError, extras.MissingExtra) as e:
        typer.echo(f"{type(e).__name__}: {e}", err=True)
        raise typer.Exit(code=1) from e


def _json_arg(value: str | None, name: str) -> dict | None:
    if value is None:
        return None
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as e:
        stripped = ""
        if value.lstrip().startswith("{") and '"' not in value and ":" in value:
            # Windows PowerShell 5.1 drops the double quotes inside an argument it passes
            # to a program: '{"topic":"x"}' arrives as {topic:x}.
            stripped = (" (it arrived without its double quotes; Windows PowerShell 5.1 "
                        "drops them: there, write each one as \\\", as in "
                        "'{\\\"topic\\\":\\\"storage\\\"}')")
        raise typer.BadParameter(f"{name} must be a JSON object: {e}{stripped}") from e
    if not isinstance(parsed, dict):
        raise typer.BadParameter(f"{name} must be a JSON object")
    return parsed


_JSON = typer.Option(False, "--json", help="print the structured result instead of text")


@app.command()
def migrate(all: bool = typer.Option(False, "--all", help="include the opt-in pgvector migration")) -> None:
    """Server: apply pending migrations to the store DATABASE_URL names (creates its
    tables; a Postgres store needs the postgres extra). A local store needs nothing:
    every local client migrates its own file when it starts."""
    from ..migrate import apply_migrations

    with _extras_said(), _store_errors_said(as_json=True):  # its output is JSON
        applied = apply_migrations(include_optional=all or None)
    _out({"applied": applied})


@app.command()
def serve() -> None:
    """Run the HTTP API + MCP server (uvicorn; the `server` extra)."""
    with _extras_said():
        extras.need("fastapi", extras.SERVER, f"{CLI_NAME} serve")
        extras.need("uvicorn", extras.SERVER, f"{CLI_NAME} serve")
        from .http_api import run
    run()


@contextlib.contextmanager
def _extras_said():
    """A command this install can't run says which extra it needs, never a traceback."""
    try:
        yield
    except extras.MissingExtra as e:
        typer.echo(f"MissingExtra: {e}", err=True)
        raise typer.Exit(code=1) from e


@app.command()
def context(
    project: str = typer.Argument(None, help="omit (or '.') for this folder's bound project"),
    niche: str = typer.Option(None),
    type: str = typer.Option(None),
    hint: str = typer.Option(None),
    budget: int = typer.Option(None),
    as_json: bool = _JSON,
) -> None:
    """Push the compact context pack for a scope (the primary read)."""
    _show(as_json, render.context, service.context, _bound(project, as_json=as_json),
          niche=niche, type=type,
          hint=hint, budget_tokens=budget)


@app.command()
def remember(
    project: str,
    type: str,
    content: str,
    niche: str = typer.Option(None),
    metadata: str = typer.Option(None, help="JSON object"),
    subject: str = typer.Option(None),
    external_id: str = typer.Option(None),
    body: str = typer.Option(None, help="long-form text, kept verbatim"),
    fields: str = typer.Option(None, help='JSON object, e.g. {"impact": 4, "effort": 2}'),
    status: str = typer.Option(None),
    supersedes: str = typer.Option(None, help="the item this is the new version of (#n)"),
    allow_sensitive: bool = typer.Option(False),
    allow_meta: bool = typer.Option(False, help="bypass the conversational-cruft lint"),
    # Off by default, as on MCP: a mistyped project or type would otherwise be created
    # silently (a 'decison' type as a note that never surfaces as a rule).
    create_missing: bool = typer.Option(
        False, "--create-missing/--require-existing",
        help="create the project, type or niche if absent (default: refuse, naming the "
             "closest existing one)",
    ),
    as_json: bool = _JSON,
) -> None:
    """Store a durable fact (passes through the hygiene gate). PROJECT '.': the bound one."""
    project = _bound(project, as_json=as_json, creating=create_missing)
    _show(as_json, lambda r: render.remembered(r, project, cli=True), service.remember,
          project=project,
          niche=niche, type=type, content=content, metadata=_json_arg(metadata, "--metadata"),
          subject=subject, external_id=external_id, body=body,
          fields=_json_arg(fields, "--fields"), status=status, supersedes=supersedes,
          source="cli", origin="user", allow_sensitive=allow_sensitive,
          allow_meta=allow_meta, create_missing=create_missing)


@app.command()
def recall(
    project: str,
    query: str = typer.Option(None),
    niche: str = typer.Option(None),
    type: str = typer.Option(None),
    limit: int = typer.Option(10),
) -> None:
    """Deprecated: use search (or list). Explicit search / browse."""
    _deprecated("recall", "search")
    _guard(service.recall, _bound(project, as_json=True), niche=niche, type=type, query=query,
           limit=limit)


@app.command(name="find-claims")
def find_claims(
    project: str,
    topic: str,
    include_superseded: bool = typer.Option(True, "--include-superseded/--no-superseded"),
) -> None:
    """Deprecated: use search --include-superseded. Drift/idea-dedup check for a topic."""
    _deprecated("find-claims", "search --include-superseded")
    _guard(service.find_claims, _bound(project, as_json=True), topic,
           include_superseded=include_superseded)


@app.command(name="log-entry")
def log_entry(
    project: str,
    date: str = typer.Option(None),
    platform: str = typer.Option(None),
    identity: str = typer.Option(None),
    lever: str = typer.Option(None),
    topic: str = typer.Option(None),
    claim: str = typer.Option(None),
    number: str = typer.Option(None),
    link_placement: str = typer.Option(None),
    outcome: str = typer.Option(None),
    niche: str = typer.Option(None),
    external_id: str = typer.Option(None),
) -> None:
    """Append a GTM content-ledger entry (the GTM import format; the agent tool is remember)."""
    _guard(service.log_entry, project=_bound(project, as_json=True, creating=True), date=date,
           platform=platform,
           identity=identity,
           lever=lever, topic=topic, claim=claim, number=number, link_placement=link_placement,
           outcome=outcome, niche=niche, external_id=external_id, source="cli")


@app.command()
def update(
    item: str = typer.Argument(..., help="#n (with --project), project#n, or any version id"),
    project: str = typer.Option(None),
    content: str = typer.Option(None),
    body: str = typer.Option(None, help='new long-form text ("" clears it)'),
    metadata: str = typer.Option(None, help="JSON object"),
    fields: str = typer.Option(None, help="JSON object; a null value removes that field"),
    status: str = typer.Option(None),
    niche: str = typer.Option(None, help='move the item to this niche ("/": project-wide)'),
    merged_into: str = typer.Option(None, help="retire it into this item (#n)"),
    subject: str = typer.Option(None, help="the key a later write replaces"),
    create_missing: bool = typer.Option(False, help="create a new --niche"),
    as_json: bool = _JSON,
) -> None:
    """Write a new version of an item (the old one stays as history). Yours: origin=user."""
    project, (item, merged_into) = _scoped(project, [item, merged_into], as_json)
    _show(as_json, lambda r: render.remembered(r, project, cli=True), service.update, item,
          project=project, content=content, body=body,
          metadata=_json_arg(metadata, "--metadata"), fields=_json_arg(fields, "--fields"),
          status=status, niche=niche, merged_into=merged_into, subject=subject,
          create_missing=create_missing, source="cli", origin="user")


@app.command()
def forget(
    item: str = typer.Argument(..., help="#n (with --project), project#n, or any version id"),
    project: str = typer.Option(None),
    reason: str = typer.Option(None, help="kept in the audit trail"),
    hard: bool = typer.Option(False, "--hard", "--force", help="delete every version for good"),
    as_json: bool = _JSON,
) -> None:
    """Withdraw an item (no read shows it; its versions stay in the store, audited), or
    delete it for good with --hard."""
    project, (item,) = _scoped(project, [item], as_json)
    _show(as_json, render.forgotten, service.forget, item, project=project, force=hard,
          reason=reason)


@app.command(name="list")
def list_(
    project: str = typer.Argument(None, help="omit to list the projects ('.': the bound one)"),
    kind: str = typer.Option(None, help="item | rule | record | note | pointer"),
    type: str = typer.Option(None),
    status: str = typer.Option(None, help="default: not finished; 'all'; or e.g. open,parked"),
    niche: str = typer.Option(None),
    agent: str = typer.Option(None, "--agent",
                              help="only items whose live version was written by this named agent"),
    since: str = typer.Option(None, "--since",
                              help="live version saved since: duration (30m, 24h, 7d, 2w) or ISO date/time in UTC"),
    stage: str = typer.Option(None, "--stage",
                              help="board stage: open | in_progress | blocked | done | dropped | active"),
    claimed_by: str = typer.Option(None, "--claimed-by",
                                   help="board claim holder: agent handle, 'stale', or 'any'"),
    sort: str = typer.Option("newest", help="newest | oldest | touched | roi | a score field"),
    group_by: str = typer.Option(None, help="type | kind | status | niche | agent"),
    cursor: str = typer.Option(None, help="from the previous page"),
    budget: int = typer.Option(None, help="tokens per page (default 2000)"),
    as_json: bool = _JSON,
) -> None:
    """Everything that matches, complete and counted; --sort roi ranks the backlog.
    Filters without a project list the folder's bound project."""
    given = [name for name, value in (("--kind", kind), ("--type", type), ("--status", status),
                                      ("--niche", niche), ("--agent", agent),
                                      ("--since", since), ("--stage", stage),
                                      ("--claimed-by", claimed_by), ("--group-by", group_by),
                                      ("--cursor", cursor), ("--budget", budget))
             if value is not None] + (["--sort"] if sort != "newest" else [])
    try:
        project = _binding.listing(_binding.find(), project, given)
    except MemError as e:
        raise _fail(e, as_json) from e
    if project is None:
        _show(as_json, render.projects, service.list_projects)
        return
    _show(as_json, render.page, service.list_items, project, kind=kind, type=type,
          status=status, niche=niche, agent=agent, since=since, stage=stage,
          claimed_by=claimed_by, sort=sort, group_by=group_by, cursor=cursor, budget=budget)


@app.command()
def proposals(
    project: str = typer.Argument(None, help="project slug ('.': bound project; omit for all projects)"),
    niche: str = typer.Option(None, "--niche", help='filter to a department/niche ("/": project-wide only)'),
    agent: str = typer.Option(None, "--agent", help="only entries written by this named agent"),
    since: str = typer.Option(None, "--since",
                              help="window (default 7d): 30m, 24h, 7d, 2w, YYYY-MM-DD, ISO UTC, or 'all'"),
    all_open: bool = typer.Option(False, "--all",
                                  help="show all open proposed rules regardless of age"),
    limit: int = typer.Option(200, "--limit", help="max entries per section (1..500)"),
    as_json: bool = _JSON,
) -> None:
    """Review proposed rules (grouped by department then agent) and recent decisions/dead ends."""
    if all_open and since is not None:
        raise _fail(InvalidInput("pass either --all or --since, not both"), as_json)
    project_arg = project.strip() if project is not None and project.strip() else None
    resolved_project = _bound(project_arg, as_json=as_json) if project_arg is not None else None
    effective_since = "all" if all_open else (since if since is not None else "7d")
    _show(as_json, render.proposals, service.proposals, project=resolved_project,
          niche=niche, agent=agent, since=effective_since, limit=limit)


@app.command()
def search(
    project: str = typer.Argument(..., help="the project ('.': the bound one), or the query "
                                            "alone in a bound folder"),
    query: str = typer.Argument(None),
    kind: str = typer.Option(None),
    type: str = typer.Option(None),
    niche: str = typer.Option(None),
    status: str = typer.Option(None),
    include_superseded: bool = typer.Option(False, "--include-superseded"),
    limit: int = typer.Option(10),
    as_json: bool = _JSON,
) -> None:
    """Find what memory says about something (old versions too with --include-superseded).
    In a bound folder the project may be left out: `search "rate limits"`."""
    if query is None:  # one argument: the query, in the folder's bound project
        project, query = ".", project
    _show(as_json, render.search, service.search, _bound(project, as_json=as_json), query,
          kind=kind, type=type,
          niche=niche, status=status, include_superseded=include_superseded, limit=limit)


@app.command()
def get(
    items: list[str] = typer.Argument(..., help="#n (with --project), project#n, or version ids"),
    project: str = typer.Option(None),
    history: bool = typer.Option(False, "--history"),
    budget: int = typer.Option(None, help="tokens per answer (default 10000, at most 12000)"),
    cursor: str = typer.Option(None, help="continues one item's history"),
    as_json: bool = _JSON,
) -> None:
    """Read items in full: body, fields, status, origin, links, and every version. Exits 1
    when none of the items could be read (a script tells "found" from "not")."""
    project, items = _scoped(project, items, as_json)
    result = _show(as_json, render.get, service.get_items, items, project=project,
                   history=history, budget=budget, cursor=cursor)
    if result is not None and not result.items and result.errors:
        raise typer.Exit(code=1)


def _deprecated(command: str, use: str) -> None:
    typer.echo(f"note: {command} is deprecated and will be removed; use {use}", err=True)


@app.command()
def projects() -> None:
    """List projects (as JSON; `list` with no project prints them as text)."""
    _guard(service.list_projects)


@app.command()
def niches(project: str) -> None:
    """List niches in a project."""
    _guard(service.list_niches, _bound(project, as_json=True))


@app.command()
def types(project: str) -> None:
    """List types in a project."""
    _guard(service.list_types, _bound(project, as_json=True))


@app.command(name="create-project")
def create_project(
    slug: str,
    title: str = typer.Option(None),
    description: str = typer.Option(None),
    preset: str = typer.Option(None, help="Starting types: 'default' (if omitted) or 'gtm'."),
) -> None:
    """Create (or fetch) a project."""
    _guard(service.create_project, slug, title, description, preset)


@app.command(name="create-type")
def create_type(
    project: str,
    slug: str,
    policy: str = typer.Option("on_query", help="always|digest|on_query|reference"),
    merge: str = typer.Option("log", help="canonical|log"),
    priority: int = typer.Option(100),
    digest_n: int = typer.Option(5),
    char_limit: int = typer.Option(None),
    subject_keys: str = typer.Option(None, help="comma-separated metadata keys"),
    description: str = typer.Option(None),
) -> None:
    """Create a memory type (defines its surfacing policy)."""
    keys = [k.strip() for k in subject_keys.split(",")] if subject_keys else None
    _guard(service.create_type, _bound(project, as_json=True), slug, surfacing_policy=policy,
           merge_mode=merge,
           subject_keys=keys, priority=priority, digest_n=digest_n, char_limit=char_limit,
           description=description)


@app.command(name="import-ledger")
def import_ledger(project: str, path: str, platform_default: str = typer.Option(None)) -> None:
    """Import an existing local content-ledger markdown/CSV file (idempotent)."""
    from ..importer.content_ledger import import_file

    _guard(import_file, project=_bound(project, as_json=True), path=path,
           platform_default=platform_default)


# --- export / import ----------------------------------------------------------


def _same_schema(as_json: bool) -> None:
    """Export and import read and write every column this release knows: a store at
    another schema level (a server not yet migrated, or one a newer release migrated)
    would lose columns or refuse rows, so both stop and say so."""
    from ..migrate import schema_levels

    level, shipped = schema_levels()
    if level != shipped:
        raise _fail(InvalidInput(
            f"the store is at schema level {level}, this release ({CLI_NAME} {release()}) "
            f"at {shipped}: export and import need the same level (`{CLI_NAME}-migrate` "
            "brings a server's store up; a newer store needs a newer release)"), as_json)


def _existing_store(what: str, as_json: bool = False) -> None:
    """A command that only reads (an export, a check, a dry run) on a local store not
    created yet says so: preparing one would create and migrate an empty file, in a data
    folder that may be the wrong one (a mistyped data folder), and answer as if empty."""
    from pathlib import Path

    from ..store import sqlite_path

    try:
        settings = get_settings()
    except config.SettingsError:
        return  # _ready says why, in its words
    path = sqlite_path(settings.database_url) if settings.local else None
    if path is not None and not Path(path).exists():
        raise _fail(InvalidInput(
            f"no store at {path} yet ({settings.database_source}): nothing to {what}. If "
            f"your memory is elsewhere, set {DATA_DIR_ENV} (the data folder) or "
            f"DATABASE_URL in {_settings_file(settings)}"), as_json)


def _transfer(fn, *args, as_json: bool = False, **kwargs) -> Any:
    """Run an export or import as a local command: the store prepared and checked, the
    caller this machine's user, a refusal said in words (JSON with --json)."""
    try:
        with _store_errors_said(as_json):
            _ready(as_json=as_json)
            _same_schema(as_json)
            return _call(fn, *args, **kwargs)
    except (MemError, extras.MissingExtra) as e:
        raise _fail(e, as_json) from e


@app.command()
def export(
    out: str = typer.Option(None, "--out", "-o",
                            help="the file to write (default: standard output)"),
    project: list[str] = typer.Option(None, "--project", "-p",
                                      help="only this project ('.': the bound one); repeat "
                                           "for more"),
    markdown: str = typer.Option(None, "--markdown",
                                 help="write Markdown files into this folder instead, for "
                                      "review in pull requests (default project: the "
                                      "folder's bound one)"),
    check: bool = typer.Option(False, "--check",
                               help="with --markdown: write nothing, exit 1 if the folder "
                                    "is stale"),
) -> None:
    """Write projects (default: every one) as a JSONL file: every version of every item,
    the links, niches and types, for a backup or a move to another store. `import`
    reads it back. With --markdown, the live items as Markdown files instead."""
    from ..core import transfer

    if markdown is not None:
        if not markdown.strip():  # an unset variable in a script: never "print it all"
            raise _fail(InvalidInput("--markdown needs a folder"), False)
        if out:
            raise _fail(InvalidInput("--out writes a JSONL file; --markdown writes a folder: "
                                     "give one of them"), False)
        try:
            _existing_store("check" if check else "export")
        except typer.Exit as e:  # --check: 2, the check couldn't run
            raise typer.Exit(code=CHECK_ERROR if check else e.exit_code) from e
        _export_markdown(markdown, project, check)
        return
    if check:
        raise _fail(InvalidInput("--check goes with --markdown"), False)
    _existing_store("export")
    projects = [_bound(p) for p in project] if project else None
    done = _transfer(transfer.export, projects)

    def write(stream) -> None:  # line by line: the file is never held whole in memory
        for line in done.iter_lines():
            stream.write(line.encode("utf-8") + b"\n")

    if out == "-":  # as `import -` reads standard input
        out = None
    if out:
        # whole or not at all: written beside the target, then renamed over it; a write
        # that fails or is interrupted leaves no partial file behind
        partial = f"{out}.partial"
        try:
            with open(partial, "wb") as f:
                write(f)
            os.replace(partial, out)
        except OSError as e:
            typer.echo(f"can't write {out}: {e}", err=True)
            raise typer.Exit(code=1) from e
        finally:
            with contextlib.suppress(OSError):
                os.remove(partial)
    else:
        sys.stdout.flush()
        write(sys.stdout.buffer)  # bytes: LF lines, whatever the console does
        sys.stdout.buffer.flush()
    c = done.counts
    summary = (f"exported {len(done.projects)} project(s) ({', '.join(done.projects) or 'none'}): "
               f"{c['version']} versions, {c['link']} links, {c['type']} types, "
               f"{c['niche']} niches" + (f" to {out}" if out else ""))
    typer.echo(summary, err=not out)
    if done.missing_steps:
        typer.echo(f"note: this store has not applied data step(s) "
                   f"{', '.join(done.missing_steps)}; an import of this file refuses it until "
                   f"they are (`{CLI_NAME}-migrate --post-deploy`)", err=True)


CHECK_ERROR = 2  # --check: 1 = the tree is stale, 2 = the check itself couldn't run


def _export_markdown(folder: str, project: list[str] | None, check: bool) -> None:
    """A Markdown tree is meant to be committed into a repository, so it holds the
    projects named, else the ones the tree already holds, else the folder's bound one:
    never every project in the store."""
    from pathlib import Path

    from ..core import markdown

    try:
        if project:
            projects = [_bound(p) for p in project]
        else:
            projects = markdown.tree_projects(Path(folder)) or [_bound(None)]
        try:
            with _store_errors_said():
                done = _transfer(markdown.export, projects, Path(folder), check=check)
        except OSError as e:
            typer.echo(f"can't {'read' if check else 'write'} {folder}: {e}", err=True)
            raise typer.Exit(code=1) from e
    except typer.Exit as e:
        # a CI step tells "stale" (1) from "the check couldn't run" (2)
        raise typer.Exit(code=CHECK_ERROR if check and e.exit_code else e.exit_code) from e
    counts = (f"{len(done.added)} added, {len(done.changed)} changed, "
              f"{len(done.removed)} removed, {done.unchanged} unchanged")
    if check:
        if not done.stale:
            typer.echo(f"{folder} is up to date ({', '.join(projects)}: {counts})")
            return
        flags = "".join(f" --project {p}" for p in projects)
        typer.echo(f"{folder} is stale ({counts}); run `{CLI_NAME} export --markdown "
                   f"{folder}{flags}` and commit the result:", err=True)
        for label, paths in (("added", done.added), ("changed", done.changed),
                             ("removed", done.removed)):
            for path in paths:
                typer.echo(f"  {label}: {path}", err=True)
        raise typer.Exit(code=1)
    typer.echo(f"{'wrote' if done.written else 'nothing to write in'} {folder} "
               f"({', '.join(projects)}: {counts})")


@app.command(name="import")
def import_(
    path: str = typer.Argument(..., help="an export file ('-': standard input)"),
    project: list[str] = typer.Option(None, "--project", "-p",
                                      help="only this project of the file; repeat for more"),
    replace: bool = typer.Option(False, "--replace",
                                 help="purge what a project of the same name holds here "
                                      "first (each item audited as a hard delete)"),
    dry_run: bool = typer.Option(False, "--dry-run",
                                 help="check the file against this store and write nothing"),
    as_json: bool = _JSON,
) -> None:
    """Import an export file's projects, all of them or none: every version keeps its id,
    item number, times and provenance. A project that already holds memories here is
    refused unless --replace."""
    import dataclasses
    import io

    from ..core import transfer

    if dry_run:  # a dry run writes nothing: not even a new, empty store to check against
        _existing_store("check the file against", as_json)
    projects = [_bound(p, as_json, creating=True) for p in project] if project else None
    try:
        # UTF-8 whatever the console's code page (a byte-order mark some editors add is
        # dropped); lines as written (the parser takes an LF or CRLF ending)
        if path == "-":
            source = io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8-sig", newline="")
        else:
            with open(path, "rb") as head:
                start = head.read(2)
            if start in (b"\xff\xfe", b"\xfe\xff"):
                raise _fail(InvalidInput(
                    f"{path} is UTF-16 text, which Windows PowerShell's `>` writes: export "
                    f"with `{CLI_NAME} export -o {path}` instead (or save the file as "
                    "UTF-8); nothing was imported"), as_json)
            source = open(path, encoding="utf-8-sig", newline="")
    except OSError as e:
        raise _fail(InvalidInput(f"can't read {path}: {e.strerror or e}"), as_json) from e
    try:
        with source:
            report = _transfer(transfer.import_, source, as_json=as_json, projects=projects,
                               replace=replace, dry_run=dry_run)
    except UnicodeDecodeError as e:
        raise _fail(InvalidInput(f"{path} is not UTF-8 text ({e.reason} at byte {e.start}): "
                                 "not an export file; nothing was imported"), as_json) from e
    if as_json:
        _out(dataclasses.asdict(report))
        return
    typer.echo(_import_text(report))


def _import_text(report) -> str:
    from ..local.paths import store_label

    lines = [f"{'would import' if report.dry_run else 'imported'} into "
             f"{store_label(get_settings())} (the file was written by release "
             f"{report.release}):"]
    width = max((len(p.slug) for p in report.projects), default=0)
    for p in report.projects:
        line = (f"  {p.slug:<{width}}  {p.action:<8}  {p.items} items ({p.versions} "
                f"versions), {p.links} links, {p.types} types, {p.niches} niches")
        if p.action == "replaced":
            line += f"; {'would purge' if report.dry_run else 'purged'} the {p.purged_items} " \
                    "items it held"
        if p.kept:
            line += f"; kept this store's {', '.join(p.kept)} (not in the file)"
        if p.ahead:
            line += (f"; {p.ahead} version(s) are dated up to {p.ahead_seconds:,.0f}s after this "
                     "store's clock (the file's store runs ahead): listings show them as "
                     "changed until this clock passes them")
        lines.append(line)
    if report.dry_run:
        lines.append("dry run: nothing was written")
    return "\n".join(lines)


# --- local mode --------------------------------------------------------------


_DATA_DIR_HELP = ("the data folder this process takes its store from (its memory.db, or "
                  f"{CONFIG_FILE} there), whatever the environment names: install writes the "
                  "one the terminal uses, for every process of a client")
_PROJECT_HELP = f"one project for every folder (as {PROJECT_ENV})"


def _pinned(data_dir: str | None, project: str | None) -> None:
    """The values install wrote for one of a client's processes. A client passes its
    processes different environments (Codex: a server gets a fixed list, a hook all of
    Codex's), so a store named there would reach one process and not the other: with the
    data folder given, only that folder (its memory.db, its config.env) decides."""
    if data_dir:
        os.environ[DATA_DIR_ENV] = data_dir
        for key in config.STORE_SETTINGS_ENV:
            os.environ.pop(key, None)
        if not project:  # a project a client's environment pins would reach one process
            os.environ.pop(PROJECT_ENV, None)
    if project:
        os.environ[PROJECT_ENV] = project
    config.get_settings.cache_clear()


_AGENT_HELP = "named agent handle to stamp on every write (e.g. support-bot)"
_NICHE_HELP = ("default department (niche path, e.g. support or support/billing) for reads "
               "and writes on non-global projects")
_HOOK_AGENT_HELP = ("named agent handle for the session banner, board ordering and direct "
                    "handoffs (must match mcp --agent)")
_HOOK_NICHE_HELP = ("default department (niche path, e.g. support) whose rules and coordination "
                    "load at session start on non-global projects")
_CHECK_AGENT_HELP = "named agent handle for direct handoffs and stale-lease ordering"
_CHECK_NICHE_HELP = "department (niche path, e.g. support) to scope board and handoff checks"


@app.command()
def mcp(
    data_dir: str = typer.Option(None, "--data-dir", help=_DATA_DIR_HELP),
    project: str = typer.Option(None, "--project", help=_PROJECT_HELP),
    agent: str = typer.Option(None, "--agent", help=_AGENT_HELP),
    niche: str = typer.Option(None, "--niche", help=_NICHE_HELP),
) -> None:
    """Serve MCP over stdio, for an agent client on this machine (Claude Code, Codex, ...).
    The client starts it; `install <client>` writes its entry."""
    from .mcp_stdio import serve as serve_stdio

    _pinned(data_dir, project)
    try:
        serve_stdio(agent=agent, niche=niche)
    except MemError as e:
        typer.echo(f"{type(e).__name__}: {e}", err=True)
        raise typer.Exit(code=1) from e


hook_app = typer.Typer(help="What an agent client's hooks run (Claude Code, Codex)",
                       no_args_is_help=True)
app.add_typer(hook_app, name="hook")


@hook_app.command(name="session-start")
def hook_session_start(
    data_dir: str = typer.Option(None, "--data-dir", help=_DATA_DIR_HELP),
    project: str = typer.Option(None, "--project", help=_PROJECT_HELP),
    server: str = typer.Option(None, "--server",
                               help="the MCP server's name, when install gave it another "
                                    f"than {CLI_NAME}: the pack names it"),
    agent: str = typer.Option(None, "--agent", help=_HOOK_AGENT_HELP),
    niche: str = typer.Option(None, "--niche", help=_HOOK_NICHE_HELP),
) -> None:
    """For a client's SessionStart hook (at start, after /clear, after compaction):
    print the bound project's rules in force, compact coordination state, and pointers
    to the rest, as plain text that fits what Claude Code and Codex keep of a hook's
    output, or one line saying why there is nothing to load. Reads the client's event
    JSON on stdin; always exits 0."""
    from ..local import hook

    _pinned(data_dir, project)
    hook.run(server, agent=agent, niche=niche)


@hook_app.command(name="check")
def hook_check(
    data_dir: str = typer.Option(None, "--data-dir", help=_DATA_DIR_HELP),
    project: str = typer.Option(None, "--project", help=_PROJECT_HELP),
    server: str = typer.Option(None, "--server",
                               help="the MCP server's name, when install gave it another "
                                    f"than {CLI_NAME}: the update names it"),
    agent: str = typer.Option(None, "--agent", help=_CHECK_AGENT_HELP),
    niche: str = typer.Option(None, "--niche", help=_CHECK_NICHE_HELP),
    all_board: bool = typer.Option(
        False, "--all-board",
        help="include all active board items, not only stale leases and unread handoffs",
    ),
) -> None:
    """Optional mid-session hook (UserPromptSubmit / PostToolUse): print unread handoff
    notes and stale board leases in scope as bounded plain text, or nothing when idle.
    Strictly read-only (never renews leases or acks notes); always exits 0."""
    from ..local import hook

    _pinned(data_dir, project)
    hook.run_check(server, agent=agent, niche=niche, all_board=all_board)


@app.command()
def install(
    client: str = typer.Argument(..., help="claude-code or codex"),
    dry_run: bool = typer.Option(False, "--dry-run", help="show what would change; write "
                                                          "nothing"),
    yes: bool = typer.Option(False, "--yes", "-y", help="apply without asking"),
    check: bool = typer.Option(False, "--check",
                               help="say whether the client is installed as this terminal "
                                    "would install it (exit 1 if not)"),
    remove: bool = typer.Option(False, "--remove",
                                help="take this install's entries out (the memory stays)"),
    command: str = typer.Option(None, "--command",
                                help="the executable the client starts (default: this one)"),
    name: str = typer.Option(None, "--name",
                             help=f"the MCP server's name (default: {CLI_NAME})"),
    agent: str = typer.Option(None, "--agent", help=_AGENT_HELP),
    niche: str = typer.Option(None, "--niche", help=_NICHE_HELP),
) -> None:
    """Connect an agent client on this machine to this memory: the memory server in its
    MCP configuration and the session-start hook, both with this terminal's data folder
    (and project, if this terminal pins one, plus optional --agent and --niche pins).
    Shows the plan and asks first."""
    from ..local import install as _install

    if check and (remove or dry_run):
        typer.echo("--check reads only: leave out --remove and --dry-run", err=True)
        raise typer.Exit(code=2)
    if remove and (agent is not None or niche is not None):
        typer.echo("--remove selects an entry by --name, not --agent or --niche", err=True)
        raise typer.Exit(code=2)
    try:
        if client not in _install.CLIENTS:
            raise _install.InstallError(f"unknown client {client!r}: "
                                        f"{' or '.join(_install.CLIENTS)}")
        t = _install.target(command=command, name=name, agent=agent, niche=niche,
                            need_exe=not (check or remove))
        if check:
            checks = _install.status(client, t)
            typer.echo(_install.render_checks(checks))
            if any(c.status == "fail" for c in checks):
                raise typer.Exit(code=1)
            return
        if yes and not dry_run:
            # Plan and write under the exclusive lock so concurrent --yes installs never
            # race an unlocked read against another process's atomic replace on Windows.
            changes = _install.apply(client, t, remove=remove)
            typer.echo(_install.describe(client, t, changes, remove=remove))
            if not any(c.changed for c in changes):
                return
        else:
            changes = _install.plan(client, t, remove=remove)
            typer.echo(_install.describe(client, t, changes, remove=remove))
            if not any(c.changed for c in changes):
                return
            if dry_run:
                typer.echo("dry run: nothing was written")
                return
            unanswered = "nothing was written: run again with --yes to apply"
            if not sys.stdin.isatty():
                typer.echo(unanswered, err=True)
                raise typer.Exit(code=1)
            try:  # a console device that never answers (Windows NUL counts as one) is EOF
                agreed = typer.confirm("Write these changes?", default=False)
            except typer.Abort:
                typer.echo("", err=True)
                typer.echo(unanswered, err=True)
                raise typer.Exit(code=1) from None
            if not agreed:
                typer.echo("nothing was written")
                raise typer.Exit(code=1)
            changes = _install.apply(client, t, remove=remove)
    except _install.InstallError as e:
        typer.echo(f"install: {e}", err=True)
        raise typer.Exit(code=1) from e
    typer.echo("done")
    typer.echo(_install.next_steps(client, t, changes, remove=remove))


@app.command()
def doctor() -> None:
    """Check the local install: where the store is, whether it is safe there (synced,
    network and WSL-mounted folders), its schema, and this folder's project binding.
    Changes nothing."""
    from ..local import doctor as _doctor

    checks = _doctor.run()
    typer.echo(_doctor.render(checks))
    if _doctor.failed(checks):
        raise typer.Exit(code=1)


@app.command()
def bind(
    project: str = typer.Argument(..., help="the project this folder's memory belongs to"),
    preset: str = typer.Option(None, help="starting types for a new project: default or gtm"),
    here: bool = typer.Option(False, "--here",
                              help="bind this folder, not the repository's root"),
) -> None:
    """Bind this folder (by default its repository's root) to a project, creating the
    project if it doesn't exist: agents started under it may then leave project out."""
    start = _binding.start_folder()
    repository = _binding.repository_root(start)
    folder = start if here else (repository or start)
    try:
        with _store_errors_said():
            existed = _call(service.find_project, project) is not None  # archived too
            slug = _call(service.create_project, project, None, None, preset)["slug"]
    except MemError as e:
        typer.echo(f"{type(e).__name__}: {e}", err=True)
        raise typer.Exit(code=1) from e
    before = _binding.find(folder, env={})
    try:
        path = _binding.write(folder, slug)
    except OSError as e:
        typer.echo(f"can't write the binding in {folder}: {e} (project {slug} exists; "
                   f"bind another folder, or set {PROJECT_ENV}={slug} in this terminal and "
                   f"run `{CLI_NAME} install <client>` again to pin it for every folder)",
                   err=True)
        raise typer.Exit(code=1) from e
    was = (f" (was {before.project})" if before.project and before.project != slug
           and before.source == str(path) else "")
    made = "" if existed else f" (project {slug} is new: created now)"
    share = ("Commit it to share the binding with every clone and teammate, or list it in "
             ".git/info/exclude to keep it to this machine." if repository is not None else
             "Delete the file to unbind the folder.")
    typer.echo(f"bound {folder} to project {slug}{was}: {path}{made}\n{share}")
    here_now = _binding.find(start, env={})
    if here_now.source != str(path):  # a binding nearer to this folder still decides
        typer.echo(f"note: {here_now.source} is nearer to {start} and still binds it to "
                   f"{here_now.project or 'nothing it can read'}; remove it, or run bind "
                   "--here", err=True)
    pinned = os.environ.get(PROJECT_ENV)
    if pinned and pinned.strip():
        typer.echo(f"note: {PROJECT_ENV}={pinned} is set in this shell and overrides the "
                   "file wherever it is set", err=True)


# --- coordination board ------------------------------------------------------
board_app = typer.Typer(
    help="Shared multi-agent coordination board (atomic leases, stages, trail)",
    no_args_is_help=True,
)
app.add_typer(board_app, name="board")


@board_app.command("show")
def board_show(
    project: str = typer.Argument(None, help="project slug (omit or '.' for the bound project)"),
    niche: str = typer.Option(None, "--niche", help="filter to a department/niche subtree"),
    stage: str = typer.Option(None, "--stage",
                              help="open | in_progress | blocked | done | dropped | active"),
    agent: str = typer.Option(None, "--agent", help="holder handle, 'stale', or 'any'"),
    item: str = typer.Option(None, "--item", help="focus on one item (#n or version id)"),
    all_items: bool = typer.Option(False, "--all", help="include done and dropped board entries"),
    as_json: bool = _JSON,
) -> None:
    """Show the shared coordination board for a project."""
    proj = _bound(project, as_json=as_json)
    _show(as_json, render.board_view, service.board_show, proj,
          niche=niche, stage=stage, agent=agent, item=item, include_done=all_items)


@board_app.command("claim")
def board_claim(
    item: str = typer.Argument(..., help="#n (with --project), project#n, or version id"),
    project: str = typer.Option(None, "--project", help="project slug (omit in a bound folder)"),
    agent: str = typer.Option(..., "--agent", help="named agent handle holding the lease"),
    ttl: int = typer.Option(None, "--ttl", help="lease duration in minutes (default 30, 1..480)"),
    stage: str = typer.Option(None, "--stage", help="in_progress | blocked"),
    blocked_on: str = typer.Option(None, "--blocked-on", help="#n or 'owner' (with --stage blocked)"),
    note: str = typer.Option(None, "--note", help="brief status note for the trail (<=240 chars)"),
    as_json: bool = _JSON,
) -> None:
    """Atomically claim an item with a lease, renew it, or take over a stale lease."""
    proj, (item,) = _scoped(project, [item], as_json)
    _show_as(as_json, agent, lambda r: render.board_action(r, cli=True),
             service.board_claim, proj, item, ttl_minutes=ttl, note=note,
             stage=stage, blocked_on=blocked_on)


@board_app.command("stage")
def board_stage(
    item: str = typer.Argument(..., help="#n (with --project), project#n, or version id"),
    stage: str = typer.Argument(..., help="open | in_progress | blocked | done | dropped"),
    project: str = typer.Option(None, "--project", help="project slug (omit in a bound folder)"),
    agent: str = typer.Option(None, "--agent", help="act as this agent handle (omit to act as owner)"),
    blocked_on: str = typer.Option(None, "--blocked-on", help="#n or 'owner' (when stage=blocked)"),
    note: str = typer.Option(None, "--note", help="brief note for the trail (<=240 chars)"),
    as_json: bool = _JSON,
) -> None:
    """Set an item's coordination stage."""
    proj, (item,) = _scoped(project, [item], as_json)
    _show_as(as_json, agent, lambda r: render.board_action(r, cli=True),
             service.board_stage, proj, item, stage, blocked_on=blocked_on, note=note)


@board_app.command("release")
def board_release(
    item: str = typer.Argument(..., help="#n (with --project), project#n, or version id"),
    project: str = typer.Option(None, "--project", help="project slug (omit in a bound folder)"),
    agent: str = typer.Option(None, "--agent", help="act as this agent handle (omit to release as owner)"),
    note: str = typer.Option(None, "--note", help="brief note for the trail (<=240 chars)"),
    as_json: bool = _JSON,
) -> None:
    """Release an active or stale lease (as the holder or as the owner)."""
    proj, (item,) = _scoped(project, [item], as_json)
    _show_as(as_json, agent, lambda r: render.board_action(r, cli=True),
             service.board_release, proj, item, note=note)


@board_app.command("note")
def board_note(
    item: str = typer.Argument(..., help="#n (with --project), project#n, or version id"),
    note: str = typer.Argument(..., help="brief progress note for the trail (<=240 chars)"),
    project: str = typer.Option(None, "--project", help="project slug (omit in a bound folder)"),
    agent: str = typer.Option(None, "--agent", help="act as this agent handle (omit to act as owner)"),
    as_json: bool = _JSON,
) -> None:
    """Append a short progress note to an item's capped board trail."""
    proj, (item,) = _scoped(project, [item], as_json)
    _show_as(as_json, agent, lambda r: render.board_action(r, cli=True),
             service.board_note, proj, item, note)


# --- agent-to-agent handoff notes --------------------------------------------
handoff_app = typer.Typer(help="Short agent-to-agent handoff notes (list, send, ack)",
                          no_args_is_help=True)
app.add_typer(handoff_app, name="handoff")


@handoff_app.command("list")
def handoff_list(
    project: str = typer.Argument(None, help="project slug (omit or '.' for the bound project)"),
    niche: str = typer.Option(None, "--niche", help="filter to a department/niche subtree"),
    item: str = typer.Option(None, "--item", help="filter to notes attached to one item (#n)"),
    to_agent: str = typer.Option(None, "--to", help="recipient handle (or 'me' with --agent)"),
    from_agent: str = typer.Option(None, "--from", help="sender handle"),
    agent: str = typer.Option(None, "--agent", help="act as this agent handle (for --to me)"),
    all_notes: bool = typer.Option(False, "--all", help="include acknowledged and expired notes"),
    limit: int = typer.Option(50, "--limit", help="maximum notes to show (1..200)"),
    as_json: bool = _JSON,
) -> None:
    """List handoff notes for a project (unread non-expired by default)."""
    proj = _bound(project, as_json=as_json)
    _show_as(as_json, agent, render.handoff_list, service.handoff_list, proj,
             niche=niche, item=item, to_agent=to_agent, from_agent=from_agent,
             include_acked=all_notes, include_expired=all_notes, limit=limit)


@handoff_app.command("send")
def handoff_send(
    project: str = typer.Argument(..., help="project slug ('.' for the bound project)"),
    body: str = typer.Argument(..., help="short handoff note text (<=400 chars)"),
    item: str = typer.Option(None, "--item", help="attach to item (#n or version id)"),
    niche: str = typer.Option(None, "--niche", help="department/niche path (or '/' for project-wide)"),
    to_agent: str = typer.Option(None, "--to", help="optional target agent handle"),
    agent: str = typer.Option(None, "--agent", help="sender agent handle (omit to send as owner)"),
    ttl: int = typer.Option(None, "--ttl", help="expiry in hours (default 72, 1..168)"),
    as_json: bool = _JSON,
) -> None:
    """Send a short handoff note (delivered in context() and get(#n))."""
    proj = _bound(project, as_json=as_json)
    _show_as(as_json, agent, lambda r: render.handoff_action(r, cli=True),
             service.handoff_send, proj, body, item=item, niche=niche,
             to_agent=to_agent, ttl_hours=ttl)


@handoff_app.command("ack")
def handoff_ack(
    note_id: str = typer.Argument(..., help="handoff note UUID"),
    project: str = typer.Option(None, "--project", help="optional project slug guard"),
    agent: str = typer.Option(None, "--agent", help="act as this agent handle (omit to ack as owner)"),
    as_json: bool = _JSON,
) -> None:
    """Acknowledge a handoff note so it no longer appears in context() packs."""
    proj = _bound(project, as_json=as_json) if project else None
    _show_as(as_json, agent, lambda r: render.handoff_action(r, cli=True),
             service.handoff_ack, note_id, project=proj)


# --- user accounts (the swap-seam CLI; no mail needed) -----------------------
user_app = typer.Typer(help="Manage user accounts", no_args_is_help=True)
app.add_typer(user_app, name="user")


def _accounts():
    """The accounts module (the server's sign-in: bcrypt, Postgres), or the extra it needs."""
    with _extras_said():
        extras.need("bcrypt", extras.SERVER, "user accounts")
        extras.need("psycopg", extras.POSTGRES, "user accounts")
    from ..core import accounts

    return accounts


@user_app.command("add")
def user_add(email: str, password: str, name: str = typer.Option(None),
             admin: bool = typer.Option(False, "--admin")) -> None:
    """Create a user account (bcrypt-hashed password; CLI-created accounts are pre-verified)."""
    accounts = _accounts()
    _guard(accounts.create_user, email, password, name=name, is_admin=admin, email_verified=True)


@user_app.command("list")
def user_list() -> None:
    """List accounts (no secrets)."""
    accounts = _accounts()
    _guard(accounts.list_users)


@user_app.command("passwd")
def user_passwd(email: str, password: str) -> None:
    """Set a user's password."""
    accounts = _accounts()
    _guard(lambda: accounts.set_password(email, password) or {"email": email, "updated": True})


@user_app.command("disable")
def user_disable(email: str) -> None:
    accounts = _accounts()
    _guard(lambda: accounts.set_active(email, False) or {"email": email, "active": False})


@user_app.command("enable")
def user_enable(email: str) -> None:
    accounts = _accounts()
    _guard(lambda: accounts.set_active(email, True) or {"email": email, "active": True})


if __name__ == "__main__":
    app()
