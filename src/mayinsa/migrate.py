"""Schema migrations (stage 1 of 2), and the ``<app>-migrate`` CLI for both stages.

Migrations are two-stage expand/contract (docs/ops/migrations.md):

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
- The pgvector migration (0002) is OPTIONAL and applied only when embeddings are
  enabled (EMBEDDINGS=on), so the base install never requires the vector
  extension.
- The SQL ships inside the package, so a pip/uvx install migrates from any cwd.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sys
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path

from . import migrate_sqlite, names
from .config import get_settings
from .core import errors
from .db import system_cursor, system_tx
from .extras import MissingExtra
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

# A folder of schema files to apply instead of the shipped ones (a development hook).
# Named for the product: a bare MIGRATIONS_DIR in a developer's shell is often another
# application's, whose SQL must never reach this store.
MIGRATIONS_DIR_ENV = names.ENV_PREFIX + "MIGRATIONS_DIR"


def _migrations_dir() -> Traversable:
    override = os.environ.get(MIGRATIONS_DIR_ENV)
    if override:
        return Path(override)
    return resources.files(__package__) / "migrations" / "postgres"


def _schema_files() -> list[Traversable]:
    return sorted(
        (f for f in _migrations_dir().iterdir() if f.name.endswith(".sql")),
        key=lambda f: f.name,
    )


def _is_optional(name: str) -> bool:
    return "pgvector" in name


def _checksum(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _level(version: str) -> int:
    """The numeric schema level of a version name ('0009_deploy_migrations' -> 9)."""
    head = version.split("_", 1)[0]
    return int(head) if head.isdigit() else -1


SchemaTooNew = errors.SchemaTooNew  # raised here at startup, and by the SQLite store on use


def schema_levels() -> tuple[int, int]:
    """(database level, level this build ships). The database level is 0 before the
    first migration. Compared by number, not by file presence, so retiring an old
    migration file never reads as the database being ahead."""
    settings = get_settings()
    path = sqlite_path(settings.database_url)
    if path is not None:
        return migrate_sqlite.database_level(path, settings), migrate_sqlite.shipped_level()
    shipped = max((_level(f.name[:-4]) for f in _schema_files()), default=0)
    with system_cursor() as cur:
        cur.execute("SELECT to_regclass('public.fg_migrations') IS NOT NULL AS ok")
        if not cur.fetchone()["ok"]:
            return 0, shipped
        cur.execute("SELECT version FROM fg_migrations")
        db_level = max((_level(r["version"]) for r in cur.fetchall()), default=0)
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
               f"{shipped}; it was migrated by a newer release")
    if strict:
        raise SchemaTooNew(f"{message}. Upgrade this client and restart it.")
    logger.warning("%s. Running anyway: the schema stage is additive.", message)


def apply_migrations(include_optional: bool | None = None) -> list[str]:
    """Apply pending migrations. Returns the list of versions applied this run."""
    settings = get_settings()
    path = sqlite_path(settings.database_url)
    if path is not None:
        # The optional pgvector layer is Postgres-only; a local file has none.
        return migrate_sqlite.apply(path, settings)
    if include_optional is None:
        include_optional = settings.embeddings_enabled

    files = _schema_files()
    applied: list[str] = []

    # Session-level advisory lock held on the thread-local connection for the whole
    # run, so two containers booting at once don't both try to apply the same file
    # (which would PK-violate fg_migrations and crash the loser's boot).
    with system_cursor() as cur:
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
            cur.execute(sql)
            cur.execute(
                "INSERT INTO fg_migrations (version, checksum) VALUES (%s, %s)",
                (version, digest),
            )
            if _is_optional(path.name) and any(
                k.startswith("0018_") for k in (*recorded, *applied)
            ):
                _ensure_embeddings_rls(cur)
        applied.append(version)

    return applied


def _ensure_embeddings_rls(cur) -> None:
    """Apply tenant RLS on fg_embeddings if an optional pgvector migration ran after 0018."""
    cur.execute(
        """
        DO $$
        BEGIN
            IF to_regclass('public.fg_embeddings') IS NOT NULL THEN
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mayinsa_rls') THEN
                    GRANT SELECT ON fg_embeddings TO mayinsa_rls;
                END IF;
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'foreground_app') THEN
                    GRANT SELECT, INSERT, UPDATE, DELETE ON fg_embeddings TO foreground_app;
                END IF;
                ALTER TABLE fg_embeddings ENABLE ROW LEVEL SECURITY;
                ALTER TABLE fg_embeddings FORCE ROW LEVEL SECURITY;
                DROP POLICY IF EXISTS fg_tenant_isolation ON fg_embeddings;
                CREATE POLICY fg_tenant_isolation ON fg_embeddings
                    FOR ALL
                    USING (
                        CASE
                            WHEN current_user = 'mayinsa_rls'
                              OR nullif(current_setting('app.user_id', true), '') IS NOT NULL THEN
                                EXISTS (
                                    SELECT 1 FROM fg_memories m
                                    JOIN fg_projects p ON p.id = m.project_id
                                    WHERE m.id = memory_id
                                      AND p.owner_user_id = nullif(current_setting('app.user_id', true), '')::uuid
                                )
                            ELSE true
                        END
                    )
                    WITH CHECK (
                        CASE
                            WHEN current_user = 'mayinsa_rls'
                              OR nullif(current_setting('app.user_id', true), '') IS NOT NULL THEN
                                EXISTS (
                                    SELECT 1 FROM fg_memories m
                                    JOIN fg_projects p ON p.id = m.project_id
                                    WHERE m.id = memory_id
                                      AND p.owner_user_id = nullif(current_setting('app.user_id', true), '')::uuid
                                )
                            ELSE true
                        END
                    );
            END IF;
        END $$;
        """
    )


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if "--post-deploy" in argv:
        from . import post_deploy

        return post_deploy.main([a for a in argv if a != "--post-deploy"])

    include_optional = "--all" in argv or "--with-pgvector" in argv
    settings = get_settings()
    try:
        applied = apply_migrations(include_optional=include_optional or None)
    except MissingExtra as e:
        print(f"MissingExtra: {e}", file=sys.stderr)
        return 1
    if applied:
        print(f"Applied migrations: {', '.join(applied)}")
    else:
        print("No pending migrations.")
    if settings.embeddings_enabled and "0002_pgvector" not in applied:
        print("(pgvector migration already present or embeddings enabled)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
