"""Post-deploy data migrations: the contract every module in this package follows.

A module is named ``mYYYY_MM_DD_<what>.py`` (lexical order is run order) and defines:

    ID: str                                  # stable, unique; the ledger key
    TITLE: str                               # one line a human reads in the deploy log
    def precondition(ctx) -> None | str | Defer   # falsy = run now; else wait, with why
    def forward(ctx) -> str                  # do the work; return a one-line report
    def verify(ctx) -> None                  # raise if the outcome is not what was owed

``forward`` and ``verify`` run in ONE transaction with the ledger write, so a failed
verify rolls the data back too. Every migration must be idempotent: it is retried on
every deploy until it settles, so re-running a half-understood state must be safe.

A module also says which stores it runs on: ``DIALECTS = ("postgres", "sqlite")``, with
``ctx.dialect`` telling its SQL which one it is talking to. Every module must run on both
(tests/unit/test_migrations_packaging.py checks).

A module that removes or renames what the previous release still reads says
``ONE_WAY = True``. A deploy keeps that release running for a while so it can go back to
it; the step waits until it is stopped, and from then on there is no way back.

An import refuses a file from a store that had not run every step, so a repaired mistake
can't come back that way. A step that changes nothing an export carries, or that repairs a
file on its way in (``on_import``), says ``REPAIRS_EXPORTS = False``: backups made before it
stay importable.

What belongs here, and not in the schema stage:
  - backfills that read the data the new code writes (the old build keeps writing the
    old shape until the new one serves),
  - contract steps (DROP/RENAME) whose precondition waits until nothing reads the old
    shape any more. The schema stage is additive only, so a rollback never meets a
    missing column.
"""

from __future__ import annotations

import importlib
import pkgutil
from dataclasses import dataclass
from types import ModuleType
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # the type only: a SQLite store's steps never need the postgres extra
    import psycopg


@dataclass(frozen=True)
class Defer:
    """Not yet. ``awaiting_person`` marks a wait that won't clear on its own."""

    reason: str
    awaiting_person: bool = False


@dataclass
class MigrationContext:
    """What a migration may touch: the run's connection, inside its transaction."""

    connection: psycopg.Connection
    release_sha: str | None = None
    dialect = "postgres"

    def execute(self, sql: str, params: Any = None) -> int:
        with self.connection.cursor() as cur:
            cur.execute(sql, params)
            return cur.rowcount

    def fetch_one(self, sql: str, params: Any = None) -> dict | None:
        with self.connection.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchone()

    def fetch_all(self, sql: str, params: Any = None) -> list[dict]:
        with self.connection.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()

    def table_exists(self, table: str) -> bool:
        row = self.fetch_one("SELECT to_regclass(%s) IS NOT NULL AS ok", (f"public.{table}",))
        return bool(row and row["ok"])

    def column_exists(self, table: str, column: str) -> bool:
        row = self.fetch_one(
            "SELECT 1 AS ok FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = %s AND column_name = %s",
            (table, column),
        )
        return row is not None


@dataclass
class SqliteMigrationContext:
    """The same, on a SQLite store's connection (``:name`` or ``?`` parameters; rows come
    back as the store's rows: times as datetimes, JSON as values)."""

    connection: Any
    release_sha: str | None = None
    dialect = "sqlite"

    def execute(self, sql: str, params: Any = None) -> int:
        return self.connection.execute(sql, params or ()).rowcount

    def fetch_one(self, sql: str, params: Any = None) -> dict | None:
        rows = self.connection.execute(sql, params or ()).fetchall()
        return rows[0] if rows else None

    def fetch_all(self, sql: str, params: Any = None) -> list[dict]:
        return self.connection.execute(sql, params or ()).fetchall()

    def table_exists(self, table: str) -> bool:
        return self.fetch_one("SELECT 1 AS ok FROM sqlite_master WHERE type = 'table' "
                              "AND name = ?", (table,)) is not None

    def column_exists(self, table: str, column: str) -> bool:
        return self.fetch_one("SELECT 1 AS ok FROM pragma_table_info(?) WHERE name = ?",
                              (table, column)) is not None


def dialects(module: ModuleType) -> tuple[str, ...]:
    """The stores a migration runs on (Postgres alone unless it declares more)."""
    return tuple(getattr(module, "DIALECTS", ("postgres",)))


def one_way(module: ModuleType) -> bool:
    """Whether the previous release stops working once this migration has run."""
    return bool(getattr(module, "ONE_WAY", False))


def repairs_exports(module: ModuleType) -> bool:
    """Whether a file exported before this step holds what the step repairs."""
    return bool(getattr(module, "REPAIRS_EXPORTS", True))


_REQUIRED = ("ID", "TITLE", "precondition", "forward", "verify")
_KNOWN_DIALECTS = {"postgres", "sqlite"}


def discover(package: str = __name__) -> list[ModuleType]:
    """Every migration module in ``package``, in run order. A module missing part of
    the contract or reusing an ID fails discovery, so a typo can't skip a step."""
    pkg = importlib.import_module(package)
    modules: list[ModuleType] = []
    for info in sorted(pkgutil.iter_modules(pkg.__path__), key=lambda i: i.name):
        if not info.name.startswith("m"):
            continue
        module = importlib.import_module(f"{package}.{info.name}")
        missing = [name for name in _REQUIRED if not hasattr(module, name)]
        if missing:
            raise ImportError(f"{module.__name__} is missing {', '.join(missing)}")
        declared = getattr(module, "DIALECTS", ("postgres",))
        if (not isinstance(declared, (tuple, list)) or not declared
                or set(declared) - _KNOWN_DIALECTS):
            raise ImportError(f"{module.__name__}: DIALECTS must be a non-empty tuple of "
                              f"{sorted(_KNOWN_DIALECTS)}, e.g. ('postgres', 'sqlite'); "
                              f"got {declared!r}")
        modules.append(module)
    ids = [m.ID for m in modules]
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes:
        raise ImportError(f"duplicate post-deploy migration ids: {', '.join(dupes)}")
    return modules
