"""Renaming and moving an area of a project."""

from __future__ import annotations

import typer

from ..core import service
from ..core.errors import InvalidInput
from .cli_run import JSON, bound, fail, show


def change_area(
    project: str = typer.Argument(..., help="project slug ('.' for the bound project)"),
    path: str = typer.Argument(..., help="the area now, e.g. gtm/reddit"),
    title: str = typer.Option(None, "--title", help="its new name; its path follows"),
    inside: str = typer.Option(None, "--inside", help="the area to move it into ('/': none)"),
    as_json: bool = JSON,
) -> None:
    """Rename an area or move it into another, with everything in it. Its old path keeps
    leading to it, so agents set up with that one go on as before."""
    if title is None and inside is None:
        raise fail(InvalidInput("pass --title, --inside or both"), as_json)
    show(as_json, lambda a: f"{a.title}: now {a.slug}. Its old path still leads to it.",
         service.change_area, bound(project, as_json=as_json), path, title=title, above=inside)
