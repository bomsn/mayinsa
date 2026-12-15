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

Levels are shared with Postgres: the baseline is level 10 (``0010_v2_baseline.sql``, the
state 0001-0010 and that release's data steps reach). Every shared memory-store schema
change ships a file for both dialects at the same level; server-only Postgres tables
(such as ``0012_agent_keys.sql``) advance Postgres alone without touching SQLite.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import sqlite3
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path

from .config import Settings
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


BASELINE = "0010_v2_baseline"

# The data steps written for Postgres before the SQLite store existed, and settled by the
# baseline: it starts from the state they bring a Postgres database to (no keyless rule
# shares a hidden key, the rule types already ask for reasons, no merge chain exists).
# They are recorded applied when the baseline is, so the ledger tells the truth from the
# first run; every later data step runs on both stores (DIALECTS).
SETTLED_BY_BASELINE = (
    "2026_10_05_unshare_keyless_rules",
    "2026_10_10_reasons_in_rule_descriptions",
    "2026_10_10_flatten_merge_chains",
    "2026_12_14_tenant_backfill",
)


def _record_settled(conn: sqlite3.Connection) -> None:
    for migration_id in SETTLED_BY_BASELINE:
        conn.execute(
            "INSERT INTO fg_deploy_migrations (id, status, applied_at, release_sha, detail) "
            "VALUES (?, 'applied', ?, NULL, ?)",
            (migration_id, to_text(utcnow()),
             f"settled by the SQLite baseline ({BASELINE}): it starts from the state this "
             "step brings a Postgres database to"))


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


def apply(path: str, settings: Settings) -> list[str]:
    """Apply pending migrations to the file at ``path``; the versions applied.

    Whether any is pending is read first, without the write lock: every client start
    comes here, and taking the lock to find nothing to do would make a start (and its
    first read) wait on any writer, an import holding the file for a minute included.
    A pending migration takes the lock and is planned again under it, so two clients
    starting at once still apply it once."""
    conn = connect(path, settings)
    try:
        if not _plan(conn)[2]:
            return []
        conn.execute("BEGIN IMMEDIATE")
        try:
            applied = _apply_locked(conn, path, settings)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    return applied


def _plan(conn: sqlite3.Connection) -> tuple[bool, dict[str, str], list[tuple[str, str, str]]]:
    """(whether the ledger exists, what it records, the migrations still to apply), with
    the checksum guard: an applied file that changed since is refused."""
    had_ledger = bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'fg_migrations'"
    ).fetchall())
    recorded: dict[str, str] = {}
    if had_ledger:
        recorded = {r["version"]: r["checksum"]
                    for r in conn.execute("SELECT version, checksum FROM fg_migrations")}

    pending: list[tuple[str, str, str]] = []
    for f in schema_files():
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


def _apply_locked(conn: sqlite3.Connection, path: str, settings: Settings) -> list[str]:
    had_ledger, recorded, pending = _plan(conn)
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
        if version == BASELINE:
            _record_settled(conn)
    now_at = max(level(v) for v in [*recorded, *(v for v, _, _ in pending)])
    conn.execute(f"PRAGMA user_version = {int(now_at)}")
    return [v for v, _, _ in pending]
