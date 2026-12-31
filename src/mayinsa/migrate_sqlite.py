"""Schema migrations (stage 1) for a SQLite store.

The same contract as Postgres' runner (``migrate.py``): files in order, each applied
once, a checksum guard against an edited file, and one transaction per run. What a
local file needs on top:

- **One migrator at a time, across processes.** The run holds the database's write lock
  (``BEGIN IMMEDIATE``) from before it reads the ledger until it commits, so two clients
  starting at once can't both apply a file; readers carry on (WAL).
- **A copy before any change.** When a migration is pending on a database that already
  holds data, the file is first backed up next to itself
  (``<name>.before-<version>-<UTC time>.bak``), read through a second connection: it
  sees exactly the committed state the run is about to change, since the run holds the
  write lock and has written nothing yet.
- **``PRAGMA user_version``** carries the schema level beside the ledger, so a newer
  build's database is recognized without reading any table (``check_schema_compatible``).

Levels are shared with Postgres: a change to what both keep ships a file for each at the same
level, and one to a table only a server has advances Postgres alone.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import sqlite3
from collections.abc import Iterable, Sequence
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path

from .config import Settings
from .core.errors import SchemaUnknown
from .store.sqlite import connect, read_only_uri, to_text, utcnow

_BOOTSTRAP = """
CREATE TABLE IF NOT EXISTS fg_migrations (
    version    text PRIMARY KEY,
    checksum   text NOT NULL,
    applied_at text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now') || '000Z')
)
"""


def schema_files() -> list[Traversable]:
    folder = resources.files(__package__) / "migrations" / "sqlite"
    return sorted((f for f in folder.iterdir() if f.name.endswith(".sql")),
                  key=lambda f: f.name)


def level(version: str) -> int:
    head = version.split("_", 1)[0]
    return int(head) if head.isdigit() else -1


def shipped_level() -> int:
    return max((level(f.name[:-4]) for f in schema_files()), default=0)


def refuse_unknown(recorded: Iterable[str], files: Sequence[Traversable], store: str) -> None:
    """Every store begins with the first file. On one that has others and not that, these files
    would only fail halfway."""
    recorded = list(recorded)
    if recorded and files[0].name[:-4] not in recorded:
        raise SchemaUnknown(f"{store} holds tables this release can't work with, made by another "
                            "one. Use it with the release that made it, or start here with a new, "
                            "empty store")


def database_level(path: str, settings: Settings) -> int:
    """The file's schema level, read without writing it: looking must not create the
    file, nor give an empty one a header (the store's own connection sets WAL mode). A
    file a writer died on outside WAL mode (a hot rollback journal) can't be read
    read-only; the store's own connection rolls the journal back, as any open does."""
    if not Path(path).exists():  # never migrated
        return 0
    try:
        conn = sqlite3.connect(read_only_uri(Path(path)), uri=True,
                               timeout=settings.lock_timeout_ms / 1000)
        try:
            return conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()
    except sqlite3.OperationalError as e:
        # SQLITE_READONLY_ROLLBACK and kin: the read itself needed a write
        if not getattr(e, "sqlite_errorname", "").startswith("SQLITE_READONLY"):
            raise
    conn = connect(path, settings)
    try:
        return conn.execute("PRAGMA user_version").fetchall()[0]["user_version"]
    finally:
        conn.close()


def statements(script: str) -> list[str]:
    """A script's statements, one at a time (a trigger body's semicolons included):
    ``executescript`` would commit the run's transaction before it starts."""
    out: list[str] = []
    buf = ""
    for line in script.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            stmt = buf.strip()
            if any(not ln.strip().startswith("--") and ln.strip()
                   for ln in stmt.splitlines()):
                out.append(stmt)
            buf = ""
    if any(ln.strip() and not ln.strip().startswith("--") for ln in buf.splitlines()):
        raise ValueError(f"incomplete SQL statement at the end of the script: {buf.strip()[:200]!r}")
    return out


def _backup(path: str, version: str, settings: Settings) -> str:
    """The copy is written under a temporary name and renamed when complete: a client
    killed mid-copy (a session closed while its server starts) leaves no ``.bak`` that
    looks whole and isn't."""
    target = f"{path}.before-{version}-{utcnow().strftime('%Y%m%dT%H%M%SZ')}.bak"
    partial = f"{target}.partial"
    source = connect(path, settings)
    try:
        dest = sqlite3.connect(partial)
        try:
            source.backup(dest)
        finally:
            dest.close()
        os.replace(partial, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(partial)
        raise
    finally:
        source.close()
    return target


def apply(path: str, settings: Settings, added: Sequence[Traversable] = ()) -> list[str]:
    """Apply pending migrations to the file at ``path``, then those an extension ``added``;
    the versions applied.

    Whether any is pending is read first, without the write lock: every client start
    comes here, and taking the lock to find nothing to do would make a start (and its
    first read) wait on any writer, an import holding the file for a minute included.
    A pending migration takes the lock and is planned again under it, so two clients
    starting at once still apply it once."""
    files = [*schema_files(), *added]
    conn = connect(path, settings)
    try:
        if not _plan(conn, files, path)[2]:
            return []
        conn.execute("BEGIN IMMEDIATE")
        try:
            applied = _apply_locked(conn, files, path, settings)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    return applied


def _plan(conn: sqlite3.Connection, files: Sequence[Traversable],
          path: str) -> tuple[bool, dict[str, str], list[tuple[str, str, str]]]:
    """(whether the ledger exists, what it records, the migrations still to apply), with
    the checksum guard: an applied file that changed since is refused."""
    had_ledger = bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'fg_migrations'"
    ).fetchall())
    recorded: dict[str, str] = {}
    if had_ledger:
        recorded = {r["version"]: r["checksum"]
                    for r in conn.execute("SELECT version, checksum FROM fg_migrations")}
    refuse_unknown(recorded, files, path)

    pending: list[tuple[str, str, str]] = []
    for f in files:
        version = f.name[:-4]
        sql = f.read_text(encoding="utf-8")
        digest = hashlib.sha256(sql.encode("utf-8")).hexdigest()
        if version in recorded:
            if recorded[version] != digest:
                raise RuntimeError(f"Migration {version} changed after being applied "
                                   "(checksum drift). Create a new migration instead of "
                                   "editing it.")
            continue
        pending.append((version, sql, digest))
    return had_ledger, recorded, pending


def _apply_locked(conn: sqlite3.Connection, files: Sequence[Traversable], path: str,
                  settings: Settings) -> list[str]:
    had_ledger, recorded, pending = _plan(conn, files, path)
    if not pending:
        return []

    if had_ledger and recorded:
        _backup(path, pending[0][0], settings)
    conn.execute(_BOOTSTRAP)
    for version, sql, digest in pending:
        for stmt in statements(sql):
            conn.execute(stmt)
        conn.execute("INSERT INTO fg_migrations (version, checksum, applied_at) "
                     "VALUES (?, ?, ?)", (version, digest, to_text(utcnow())))
    now_at = max(level(v) for v in [*recorded, *(v for v, _, _ in pending)])
    conn.execute(f"PRAGMA user_version = {int(now_at)}")
    return [v for v, _, _ in pending]
