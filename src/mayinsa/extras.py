"""Optional installs. The core (the memory service on a local SQLite file, over stdio
or the CLI) needs only the MCP SDK, pydantic, typer and anyio. A Postgres store needs
the ``postgres`` extra (psycopg), the HTTP server and its dashboard the ``server``
extra, embeddings the ``pgvector`` extra. Code that needs one imports it through
``need``, so a light install that reaches it says exactly what to install instead of
failing with a bare ImportError somewhere deep."""

from __future__ import annotations

import importlib
from types import ModuleType

from . import names

POSTGRES = "postgres"
SERVER = "server"
PGVECTOR = "pgvector"


class MissingExtra(RuntimeError):
    """Something this install doesn't have was asked for; the message says how to add it."""


def need(module: str, extra: str, what: str) -> ModuleType:
    """``module``, imported; or MissingExtra naming what needs it and the extra. Only
    the module's own absence counts: one that is installed but fails to import (a
    broken install, a missing system library) raises its own error, so it isn't
    mistaken for a missing extra."""
    try:
        return importlib.import_module(module)
    except ModuleNotFoundError as e:
        top = module.split(".")[0]
        if e.name is None or (e.name != module and e.name != top
                              and not module.startswith(e.name + ".")):
            raise
        # Double quotes: cmd.exe passes single quotes through to pip.
        raise MissingExtra(
            f"{what} needs the {extra!r} extra, which this install doesn't have "
            f"(no {module}): pip install \"{names.APP}[{extra}]\"") from e
