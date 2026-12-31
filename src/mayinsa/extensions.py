"""How a separately installed package adds to a server: the hosted product's own part.

This package works alone and knows nothing about what is added to it. An extension
announces itself with a Python entry point in ``ENTRY_POINT_GROUP``, so installing it is
what turns it on. The process keeps one list of them (``installed``), and whoever has a
question for them asks that list.

Nothing here is skipped quietly. A server without the part it was meant to run with would
serve people under the wrong rules, so an extension that is installed and does not load
stops it, and so does ``HOSTED=true`` with none installed. The migrations ask first
(``migrate.main``), which stops a container before it changes the database.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from importlib import metadata
from typing import TYPE_CHECKING, Any

from . import names

if TYPE_CHECKING:
    from importlib.resources.abc import Traversable

    import psycopg
    from fastapi import FastAPI

    from .config import Settings
    from .core.limits import Limits
    from .models import ContextPack, ItemDetail, MemoryItem, Section
    from .store import ReadTx, Row, Store, WriteTx

logger = logging.getLogger(names.APP)

ENTRY_POINT_GROUP = "mayinsa.cloud"


class ExtensionError(RuntimeError):
    """The server must not start. The message says why and what to do about it."""


@dataclass(frozen=True)
class ToolKit:
    """What a tool of an extension is built with, the same as the engine's own."""

    # Publishes a function as a tool; takes what ``MCPServer.tool`` takes.
    tool: Callable[..., Callable]
    project_of: Callable[[str | None], str]  # the project a call means
    # The project and the items a call names, where it may have left the project out.
    scope: Callable[[str | None, Iterable[str | None]], tuple[str | None, list[str | None]]]
    text: Callable[..., Any]  # runs a core call off the event loop and renders its answer


@dataclass(frozen=True)
class Connection:
    """A program that signs in as an app does and is none: it registers for ``scope``, reaches
    the addresses under ``path`` and nothing else, and takes no app's place."""

    scope: str
    path: str
    most: int  # of them in one workspace
    called: str  # several of them, as a sentence names them: "computers"
    wants: str  # what its person is asked to say yes to: "wants to ..."


@dataclass(frozen=True)
class Saved:
    """A memory that was just written, for whoever has something to say to its writer."""

    row: Row  # the new version, with the number of its item
    type: Row
    niche: str | None  # the path of its area
    replaced: Row | None = None  # the version before
    newly_in_force: bool = False  # a rule that was not in force before
    similar: tuple[int, ...] = ()  # items its writer is told restate it


class Records:
    """What an extension adds to the export of a project. A file may lack all of it: it then
    comes from a store without that extension."""

    # Each kind of record: its fields, and how the value of each is checked (transfer_fields).
    kinds: Mapping[str, Mapping[str, Callable[[Any], Any]]] = {}
    # The fields it adds to a project's own record: the check, and what a file without it means.
    project: Mapping[str, tuple[Callable[[Any], Any], Any]] = {}

    def of(self, tx: ReadTx, project: Row, areas: Mapping[str, str]) -> Iterator[tuple[str, Row]]:
        """The rows of a project, each with its kind. ``areas``: the path of each area by id."""
        yield from ()

    def holds(self, project: Row) -> bool:
        """Whether this project holds something of it, or did: its numbers are then in use."""
        return False

    def problems(self, project: Row, rows: Mapping[str, list[Row]], items: set[int],
                 areas: set[str]) -> Iterator[tuple[int, str]]:
        """What does not fit together in a file, with the line it stands on."""
        yield from ()

    def restore(self, tx: WriteTx, project: Row, was: Row | None, rows: Mapping[str, list[Row]],
                areas: Mapping[str, str]) -> None:
        """Puts a project's rows back. ``was``: the empty project it takes the place of."""


class Extension:
    """One that adds nothing. A real one fills in what it brings."""

    name: str
    # Columns of its own tables a SQLite store hands out as what they mean: JSON, yes or no.
    json_columns: frozenset[str] = frozenset()
    yes_or_no_columns: frozenset[str] = frozenset()
    # What it tells an app as it connects, after this package's own words.
    instructions: str = ""
    connections: Sequence[Connection] = ()
    records: Records = Records()

    # ---- the server

    def register_routes(self, app: FastAPI) -> None:
        """Add this extension's HTTP routes to the server. Its own way to sign in
        (``interfaces.entrance``) is set here too."""

    def add_tools(self, kit: ToolKit) -> None:
        """Add its own tools for apps, after this package's."""

    def store(self) -> Store | None:
        """Where the caller's memory is kept (``identity.current``), when that is not this
        server's own tables. Asked whenever the store is used."""
        return None

    def limits(self, workspace_id: str, cur: psycopg.Cursor | None) -> Limits | None:
        """How much this workspace may hold, when the settings don't say it. ``cur``: that of a
        transaction under way, if any."""
        return None

    def schema_files(self, dialect: str) -> Sequence[Traversable]:
        """Its own additive `.sql` files for "postgres" or "sqlite", applied after this
        package's (migrate.py). A name starts with a word, never a number: the numbers are this
        package's levels."""
        return ()

    # ---- what an app reads

    def rules_first(self, rules: list[MemoryItem], task: str) -> list[MemoryItem]:
        """All of these rules, in the order a pack has room for them: the ones that matter most
        for this task first. They come in their usual order."""
        return rules

    def pack_sections(self, tx: ReadTx, project: Row, areas: list[str] | None,
                      pack: ContextPack) -> list[Section]:
        """What an app starting a task should see beside the memories in ``pack``, each part
        within a limit of its own. ``areas``: the ids of the one it works in, those above it and
        those below it; None for the whole project."""
        return []

    def item_sections(self, tx: ReadTx, project_id: str, item_no: int,
                      item: ItemDetail) -> list[Section]:
        """What else there is to say about an item that is shown in full."""
        return []

    def item_tags(self, tx: ReadTx, project_id: str, item_nos: list[int]) -> dict[int, str]:
        """A few words behind the line of an item in a list."""
        return {}

    def save_sections(self, tx: WriteTx, saved: Saved) -> list[Section]:
        """What the writer of a memory should hear about it while it still knows what it meant.
        The save is done, and stays."""
        return []

    def pack_was_given(self, project_id: str, area_id: str | None, pack: ContextPack) -> None:
        """An app got this pack, so it has what is in it. ``area_id``: the one it works in."""

    def items_were_given(self, project_id: str, item_nos: list[int], in_full: bool) -> None:
        """An app found these by searching, listing or opening them, in full or cut short."""

    def after_answer(self, project: str, tool: str) -> Iterator[str]:
        """What the calling app has to know by now, to be added to the answer of any tool. One
        piece at a time, each noted as told only when it is given: if the next one fails, those
        before it still arrive."""
        yield from ()

    # ---- what happens

    def heard_from(self) -> None:
        """The calling app was heard from. Called once a request, before it is answered."""

    def before_item_leaves(self, tx: WriteTx, item: Row, action: str, actor: str | None) -> None:
        """A live item is about to be merged into another or forgotten (``action``: "merge",
        "forget"). Raising a ``MemError`` refuses it."""

    def item_finished(self, tx: WriteTx, item: Row, status: str, actor: str | None) -> None:
        """The new version of an item says it is done or dropped. May refuse as well."""

    def item_withdrawn(self, tx: WriteTx, project_id: str, item_no: int, actor: str | None,
                       merged_into: int | None = None) -> None:
        """An item is gone from every read, or lives on in another one."""

    def items_erased(self, tx: WriteTx, project_id: str, item_nos: list[int]) -> None:
        """These were deleted for good, and nothing may repeat their words."""

    def every_minute(self) -> None:
        """What it looks after by itself. Called by the one background worker, in turn."""

    def every_day(self, store: Store) -> None:
        """What it lets go of in one store, before this package puts away its own old rows."""


_installed: tuple[Extension, ...] = ()


def installed() -> tuple[Extension, ...]:
    """Those this process runs with. None before ``load``, and none for a SQLite file."""
    return _installed


def add_tools(kit: ToolKit) -> None:
    for each in _installed:
        each.add_tools(kit)


def connection(scope: str | None) -> Connection | None:
    """The kind of connection that registers for this, or None: an app."""
    return next((c for each in installed() for c in each.connections if c.scope == scope), None)


def load(settings: Settings) -> tuple[Extension, ...]:
    """Finds them, by name, and keeps them. Raises ExtensionError when the server must stop."""
    global _installed
    if settings.uses_sqlite:
        if settings.hosted:
            raise ExtensionError("HOSTED is on and DATABASE_URL names a SQLite file. A hosted "
                                 "server needs Postgres")
        return ()
    entry_points = metadata.entry_points(group=ENTRY_POINT_GROUP)
    found = tuple(_loaded(each) for each in sorted(entry_points, key=lambda each: each.name))
    if settings.hosted and not found:
        raise ExtensionError("HOSTED is on and no extension is installed. Deploy an image that "
                             "contains it, or remove HOSTED to run your own copy without one")
    _installed = found
    return found


def _loaded(entry_point: metadata.EntryPoint) -> Extension:
    try:
        extension = entry_point.load()()
    except Exception as e:  # allow-broad: whatever it raised, the server stops and says so
        raise ExtensionError(
            f"the installed extension {entry_point.name!r} ({entry_point.value}) does not "
            f"load: {type(e).__name__}: {e}. Repair it or uninstall it") from e
    if not isinstance(extension, Extension):
        raise ExtensionError(
            f"the installed extension {entry_point.name!r} ({entry_point.value}) was made for "
            "another version of this package. Install the two versions that belong together")
    return extension
