"""What waits for a person's word: the rules their agents suggest, and what may be out of date."""

from __future__ import annotations

import typer

from ..core import checks as core_checks, render, service
from ..core.errors import InvalidInput
from .cli_run import JSON, bound, fail, show


def suggestions(
    project: str = typer.Argument(None, help="project slug ('.': bound project; omit for all projects)"),
    area: str = typer.Option(None, "--area", help='only this area ("/": what holds for the whole project)'),
    agent: str = typer.Option(None, "--agent", help="only entries written by this named agent"),
    since: str = typer.Option(None, "--since",
                              help="window (default 7d): 30m, 24h, 7d, 2w, YYYY-MM-DD, ISO UTC, or 'all'"),
    all_open: bool = typer.Option(False, "--all",
                                  help="show all open suggested rules regardless of age"),
    limit: int = typer.Option(200, "--limit", help="max entries per section (1..500)"),
    as_json: bool = JSON,
) -> None:
    """Review suggested rules (by area, then agent) and recent decisions and failed ideas."""
    if all_open and since is not None:
        raise fail(InvalidInput("pass either --all or --since, not both"), as_json)
    project_arg = project.strip() if project is not None and project.strip() else None
    resolved_project = bound(project_arg, as_json=as_json) if project_arg is not None else None
    effective_since = "all" if all_open else (since if since is not None else "7d")
    show(as_json, render.proposals, service.proposals, project=resolved_project,
         niche=area, agent=agent, since=effective_since, limit=limit)


def checks(as_json: bool = JSON) -> None:
    """What it is time to look at again, in every project, and how to say it still holds."""
    show(as_json, core_checks.render_due, service.due_checks)
