"""Schema migrations (stage 1 of 2), and the ``<app>-migrate`` CLI for both stages.

Migrations are two-stage expand/contract (docs/ops/upgrades.md):

1. **Schema** (this module): ``migrations/postgres/NNNN_*.sql`` in the package, applied in
   order BEFORE the new code serves (container start, deploy.sh). Additive only, so the
   build still serving during a deploy, or a rolled-back one, never meets a missing
   column.
2. **Post-deploy** (``post_deploy.py``): ledgered Python data migrations, run AFTER the
   new code serves -- backfills, and the contract steps (drops/renames) that wait until
   nothing reads the old shape.

Schema-stage properties:
- Idempotent: an already-applied version is skipped.
- Drift guard: if a file's checksum changed after it was applied, we refuse and
  report, rather than silently diverging from the live DB.
- A database starts with the first file. One that has others and not that is refused in words.
- A file named ``optional_`` is applied only when its feature is on (EMBEDDINGS=on for
  pgvector), so the base install never requires the vector extension.
- An installed extension brings files of its own (``extensions.py``). They run last, by the
  same rules, and don't count towards the schema level.
- The SQL ships inside the package, so a pip/uvx install migrates from any cwd.
"""

from __future__ import annotations

import hashlib
import logging
import sys
from collections.abc import Sequence
from importlib import resources
from importlib.resources.abc import Traversable

from . import extensions, migrate_sqlite
from .config import get_settings
from .core import errors
from .db import system_cursor, system_tx
from .extras import MissingExtra
from .logging_cfg import error_without_words
from .store import sqlite_path

# Fixed advisory-lock key so concurrent container starts serialize migration apply.
_MIGRATION_LOCK_KEY = 8237651

_BOOTSTRAP = """
CREATE TABLE IF NOT EXISTS fg_migrations (
    version    text PRIMARY KEY,
    checksum   text NOT NULL,
    applied_at timestamptz NOT NULL DEFAULT now()
);
"""

logger = logging.getLogger(__name__)


def _migrations_dir() -> Traversable:
    return resources.files(__package__) / "migrations" / "postgres"


def _schema_files() -> list[Traversable]:
    return sorted(
        (f for f in _migrations_dir().iterdir() if f.name.endswith(".sql")),
        key=lambda f: f.name,
    )


def _is_optional(name: str) -> bool:
    return name.startswith("optional_")


def _checksum(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


SchemaTooNew = errors.SchemaTooNew  # raised here at startup, and by the SQLite store on use


def schema_levels() -> tuple[int, int]:
    """(database level, level this build ships). The database level is 0 before the
    first migration."""
    settings = get_settings()
    path = sqlite_path(settings.database_url)
    if path is not None:
        return migrate_sqlite.database_level(path, settings), migrate_sqlite.shipped_level()
    shipped = max((migrate_sqlite.level(f.name) for f in _schema_files()), default=0)
    with system_cursor() as cur:
        cur.execute("SELECT to_regclass('public.fg_migrations') IS NOT NULL AS ok")
        if not cur.fetchone()["ok"]:
            return 0, shipped
        cur.execute("SELECT version FROM fg_migrations")
        db_level = max((migrate_sqlite.level(r["version"]) for r in cur.fetchall()), default=0)
    return db_level, shipped


def check_schema_compatible(*, strict: bool) -> None:
    """Flag a database migrated past what this build knows.

    On a server the schema stage is additive, so older code keeps working against a
    newer schema and refusing to boot would turn a rollback into an outage: warn
    loudly instead. ``strict`` (for local multi-process stores, where clients upgrade
    independently) refuses outright.
    """
    db_level, shipped = schema_levels()
    if db_level <= shipped:
        return
    message = (f"database schema is at level {db_level} but this build only knows up to "
               f"{shipped}; another release made it")
    if strict:
        raise SchemaTooNew(f"{message}. Upgrade this client and restart it, or use the release that made it.")
    logger.warning("%s. Running anyway: the schema stage is additive.", message)


def extension_files(installed: Sequence[extensions.Extension],
                    dialect: str = "postgres") -> list[Traversable]:
    """What the installed extensions add to the schema, each extension's files in order."""
    files = [file for each in installed
             for file in sorted(each.schema_files(dialect), key=lambda f: f.name)]
    for file in files:
        if migrate_sqlite.level(file.name) != -1:
            raise extensions.ExtensionError(
                f"the extension file {file.name} is named like one of this package's own")
    return files


def apply_migrations(include_optional: bool | None = None,
                     added: Sequence[Traversable] = ()) -> list[str]:
    """Apply pending migrations, then those an extension ``added``. Returns the versions
    applied this run."""
    settings = get_settings()
    path = sqlite_path(settings.database_url)
    if path is not None:
        # The optional pgvector layer is Postgres-only; a local file has none.
        return migrate_sqlite.apply(path, settings, added)
    if include_optional is None:
        include_optional = settings.embeddings_enabled

    files = [*_schema_files(), *added]
    applied: list[str] = []

    # Session-level advisory lock held on the thread-local connection for the whole
    # run, so two containers booting at once don't both try to apply the same file
    # (which would PK-violate fg_migrations and crash the loser's boot).
    with system_tx() as cur:
        cur.execute("SET LOCAL statement_timeout = '15min'")  # the other one's index builds
        cur.execute("SET LOCAL lock_timeout = 0")
        cur.execute("SELECT pg_advisory_lock(%s)", (_MIGRATION_LOCK_KEY,))
    try:
        applied = _apply_locked(files, include_optional)
    finally:
        with system_cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(%s)", (_MIGRATION_LOCK_KEY,))
    return applied


def _apply_locked(files: list[Traversable], include_optional: bool) -> list[str]:
    applied: list[str] = []
    with system_tx() as cur:
        cur.execute(_BOOTSTRAP)
        cur.execute("SELECT version, checksum FROM fg_migrations")
        recorded = {row["version"]: row["checksum"] for row in cur.fetchall()}
    migrate_sqlite.refuse_unknown(recorded, files, "this database")

    for path in files:
        version = path.name[:-4]
        if _is_optional(path.name) and not include_optional:
            continue
        sql = path.read_text(encoding="utf-8")
        digest = _checksum(sql)

        if version in recorded:
            if recorded[version] != digest:
                raise RuntimeError(
                    f"Migration {version} changed after being applied "
                    f"(checksum drift). Create a new migration instead of editing it."
                )
            continue

        # Each migration file runs in its own transaction.
        with system_tx() as cur:
            # A connection's own limits are a request's. Building an index may take minutes
            # here; waiting for a lock may not, since every request queues up behind that wait.
            cur.execute("SET LOCAL statement_timeout = '10min'")
            cur.execute("SET LOCAL lock_timeout = '5s'")
            cur.execute(sql)
            cur.execute(
                "INSERT INTO fg_migrations (version, checksum) VALUES (%s, %s)",
                (version, digest),
            )
        applied.append(version)

    return applied


def prepare(include_optional: bool | None = None) -> list[str]:
    """Stage 1 for this server and every extension installed on it. The extensions load first,
    before the database changes for a server that won't start."""
    settings = get_settings()
    added = extension_files(extensions.load(settings),
                            "sqlite" if settings.uses_sqlite else "postgres")
    return apply_migrations(include_optional=include_optional, added=added)


def _refused_by_the_database() -> tuple[type[BaseException], ...]:
    psycopg = sys.modules.get("psycopg")  # never loaded: the store is a file
    return (psycopg.Error,) if psycopg else ()


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if "--post-deploy" in argv:
        from . import post_deploy

        return post_deploy.main([a for a in argv if a != "--post-deploy"])

    include_optional = "--all" in argv
    try:
        applied = prepare(include_optional or None)
    except (MissingExtra, extensions.ExtensionError, errors.SchemaUnknown) as e:
        print(f"{type(e).__name__}: {e}", file=sys.stderr)
        return 1
    except _refused_by_the_database() as e:  # its words can repeat a row
        print(f"a schema migration failed: {error_without_words(e)}", file=sys.stderr)
        return 1
    if applied:
        print(f"Applied migrations: {', '.join(applied)}")
    else:
        print("No pending migrations.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
