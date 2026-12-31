"""How a command runs: the store made ready, the core call made as this machine's user, and
its answer or refusal printed as text, or as JSON with --json."""

from __future__ import annotations

import contextlib
import json
from typing import Any

import typer
from pydantic import BaseModel

from .. import config, extensions, extras
from ..config import get_settings
from ..core import render, workspaces
from ..core.errors import MemError
from ..identity import Caller, acting_as
from ..local import binding as _binding
from ..names import APP as CLI_NAME, CONFIG_FILE, LOCAL_ACTOR

# The client a CLI write records, so a pack shows it came from the user's own terminal.
CLIENT = render.CLI_CLIENT


def settings_file(settings: config.Settings) -> str:
    """The file a local client's settings are written in (the data folder's config.env),
    named the way a person can find it."""
    return settings.own_env_path or f"{CONFIG_FILE} in the data folder"


_prepared = False


def begin() -> None:
    """Once per command: its notes and checks belong to that command."""
    global _prepared
    _prepared = False


def _say_which_store(settings: config.Settings) -> None:
    """Wherever another one was plausibly meant, or the file lies in a synced or network place."""
    from pathlib import Path

    from ..local.paths import ignored_folder_database, local_warnings, store_label
    from ..store import sqlite_path

    if settings.store_from_environment:
        typer.echo(f"note: store {store_label(settings)}; DATABASE_URL in "
                   f"{settings_file(settings)} picks the store for local commands", err=True)
    ignored = ignored_folder_database(settings)
    if ignored is not None:
        typer.echo(f"note: {ignored} names a database; local commands never read a "
                   f"folder's .env and use {store_label(settings)} (DATABASE_URL in "
                   f"{settings_file(settings)} picks the store)", err=True)
    file = sqlite_path(settings.database_url)
    for warning in local_warnings(Path(file)) if file else []:
        typer.echo(f"warning: {file}: {warning}", err=True)


def ready(as_json: bool = False) -> None:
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
        from ..local import startup

        _say_which_store(settings)
        try:
            done = startup.prepare(on_wait=lambda said: typer.echo(said, err=True))
        except Exception as e:  # allow-broad: a start that can't prepare says why, and stops
            if as_json:
                typer.echo(json.dumps({"error": type(e).__name__, "message": str(e)}))
            else:
                typer.echo(f"{type(e).__name__}: {e} (`{CLI_NAME} doctor` checks the install)",
                           err=True)
            raise typer.Exit(code=1) from e
        for line in done.problems:
            typer.echo(f"note: {line}", err=True)
    try:
        extensions.load(settings)  # on a server, a command reads and exports what they keep too
    except extensions.ExtensionError as e:
        raise fail(e, as_json) from e
    _prepared = True


def call(fn, *args, **kwargs) -> Any:
    ready()
    # whoever types a command is this machine's user, as a local MCP session's caller
    with acting_as(Caller(actor=LOCAL_ACTOR, client=CLIENT)):
        return workspaces.run_operating(fn, *args, **kwargs)


def fail(e: MemError | extensions.ExtensionError, as_json: bool) -> typer.Exit:
    """A refusal as the command's output says it: JSON with --json, else on stderr."""
    if as_json:
        typer.echo(json.dumps({"error": type(e).__name__, "message": str(e)}))
    else:
        typer.echo(f"{type(e).__name__}: {e}", err=True)
    return typer.Exit(code=1)


def bound(project: str | None, as_json: bool = False, *, creating: bool = False) -> str:
    """The project a command names, else (None or ".") the folder's bound one, which
    must exist unless the command may create it (``creating``)."""
    try:
        here = _binding.find()
        slug = _binding.project(here, project)
        if not creating:
            ready(as_json=as_json)  # the store, to look the bound project up
            _binding.bound_exists(here, project, slug)
        return slug
    except MemError as e:
        raise fail(e, as_json) from e


def scoped(project: str | None, item_refs: list[str | None],
            as_json: bool = False) -> tuple[str | None, list[str | None]]:
    """``(project, references)`` with the folder's binding (``binding.scope_refs``)."""
    try:
        return _binding.scope_refs(_binding.find(), project, item_refs)
    except MemError as e:
        raise fail(e, as_json) from e


def out(obj: Any) -> None:
    typer.echo(json.dumps(obj, indent=2, default=lambda o: o.model_dump(by_alias=True)
                          if isinstance(o, BaseModel) else str(o)))


def store_failure(e: BaseException) -> bool:
    """A store that can't be used (unreachable, refusing the role, locked past the wait):
    a driver's OperationalError or InterfaceError. A programming or integrity error is
    a bug, and keeps its traceback."""
    if type(e).__module__.split(".")[0] not in ("psycopg", "sqlite3"):
        return False
    return any(c.__name__ in ("OperationalError", "InterfaceError") for c in type(e).__mro__)


@contextlib.contextmanager
def store_errors_said(as_json: bool = False):
    """A store that fails mid-command is said in words (JSON with --json), the store
    named and its password masked, and the command stops."""
    try:
        yield
    except Exception as e:  # allow-broad: what is not the store's failure is raised again
        if not store_failure(e):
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


def guard(fn, *args, **kwargs) -> Any:
    try:
        with store_errors_said(as_json=True):
            ready(as_json=True)
            result = call(fn, *args, **kwargs)
            out(result)
            return result
    except (MemError, extras.MissingExtra) as e:
        typer.echo(json.dumps({"error": type(e).__name__, "message": str(e)}))
        raise typer.Exit(code=1) from e


def show(as_json: bool, render_fn, fn, *args, **kwargs) -> Any:
    """Text by default (what an agent reads), the structured result with --json. The
    result is returned, for a command whose exit status depends on it."""
    if as_json:
        return guard(fn, *args, **kwargs)
    try:
        with store_errors_said():
            result = call(fn, *args, **kwargs)
            typer.echo(render_fn(result))
            return result
    except (MemError, extras.MissingExtra) as e:
        typer.echo(f"{type(e).__name__}: {e}", err=True)
        raise typer.Exit(code=1) from e


@contextlib.contextmanager
def extras_said():
    """A command this install can't run says what it needs, never a traceback."""
    try:
        yield
    except (extras.MissingExtra, extensions.ExtensionError) as e:
        typer.echo(f"{type(e).__name__}: {e}", err=True)
        raise typer.Exit(code=1) from e


CHECK_ON = typer.Option(None, help="the day to ask whether it still holds (2027-03-01, +90d, none)")
JSON = typer.Option(False, "--json", help="print the structured result instead of text")
