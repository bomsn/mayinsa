"""The commands only a server has: its accounts, how it is used, and how it is doing."""

from __future__ import annotations

from collections.abc import Callable

import typer

from .. import extras


def add_to(app: typer.Typer, *, guard: Callable, extras_said: Callable) -> None:
    """Add them. ``guard`` runs a call and prints its result or its refusal;
    ``extras_said`` turns a missing extra into words."""
    _add_numbers(app, guard, extras_said)
    _add_keys(app, guard, extras_said)
    users = typer.Typer(help="Manage user accounts", no_args_is_help=True)
    app.add_typer(users, name="user")

    def accounts():
        """The accounts module (the server's sign-in: bcrypt, Postgres), or the extra it needs."""
        with extras_said():
            extras.need("bcrypt", extras.SERVER, "user accounts")
            extras.need("psycopg", extras.POSTGRES, "user accounts")
        from ..core import accounts

        return accounts

    @users.command("add")
    def add(email: str, password: str, name: str = typer.Option(None),
            admin: bool = typer.Option(False, "--admin")) -> None:
        """Create a user account (bcrypt-hashed password; CLI-created accounts are pre-verified)."""
        guard(accounts().create_user, email, password, name=name, is_admin=admin,
              email_verified=True)

    @users.command("list")
    def list_() -> None:
        """List accounts (no secrets)."""
        guard(accounts().list_users)

    @users.command("passwd")
    def passwd(email: str, password: str) -> None:
        """Set a user's password."""
        who = accounts()
        guard(lambda: who.set_password(email, password) or {"email": email, "updated": True})

    @users.command("disable")
    def disable(email: str) -> None:
        who = accounts()
        guard(lambda: who.set_active(email, False) or {"email": email, "active": False})

    @users.command("enable")
    def enable(email: str) -> None:
        who = accounts()
        guard(lambda: who.set_active(email, True) or {"email": email, "active": True})


def _add_keys(app: typer.Typer, guard: Callable, extras_said: Callable) -> None:
    """Keys for apps that cannot sign in by themselves."""
    keys = typer.Typer(help="Make and end keys for apps", no_args_is_help=True)
    app.add_typer(keys, name="key")

    def agent_keys():
        with extras_said():
            extras.need("psycopg", extras.POSTGRES, "keys for apps")
        from ..core import agent_keys

        return agent_keys

    @keys.command("add")
    def add(name: str = typer.Argument(help="the app it is for, e.g. claude-code"),
            project: str = typer.Option(None, help="the project it works in unless told otherwise"),
            area: str = typer.Option(None, help="the area it works in unless told otherwise")) -> None:
        """Make a key for an app. It is shown once: only a fingerprint of it is kept."""
        guard(agent_keys().create_key, name, default_project=project, default_niche=area,
              actor="cli")

    @keys.command("list")
    def list_() -> None:
        """The keys there are, when each was last used, and which have ended."""
        guard(agent_keys().list_keys)

    @keys.command("end")
    def end(key_id: str) -> None:
        """Stop a key from working, at once."""
        guard(agent_keys().revoke_key, key_id, actor="cli")


def _add_numbers(app: typer.Typer, guard: Callable, extras_said: Callable) -> None:
    """How the server is used and how it is doing."""
    def needs_postgres(what: str) -> None:
        with extras_said():
            extras.need("psycopg", extras.POSTGRES, what)

    @app.command("tool-calls")
    def tool_calls(days: int = typer.Option(30, min=1, help="how many days back, today included")) -> None:
        """How often each MCP tool was called on this server, and the last day it was."""
        needs_postgres("the tool counts")
        from ..core import tool_calls

        guard(tool_calls.since, days)

    hours_back = typer.Option(24, min=1, help="how many hours back")

    @app.command("faults")
    def faults(hours: int = hours_back) -> None:
        """What went wrong on this server: the kind of error and its place in the code, never
        what somebody was saving."""
        needs_postgres("the list of faults")
        from ..core import faults

        guard(faults.recent, hours)

    @app.command("timings")
    def timings(hours: int = hours_back) -> None:
        """How long this server takes, slowest route first. `within_ms` is the time 95 of 100
        calls stayed within."""
        needs_postgres("the timings")
        from ..core import timings

        guard(timings.slowest, hours)
