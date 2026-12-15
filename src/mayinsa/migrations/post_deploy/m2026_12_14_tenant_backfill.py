"""Backfill project/key ownership and retire the single-tenant project slug constraint."""

from __future__ import annotations

DIALECTS = ("postgres", "sqlite")

ID = "2026_12_14_tenant_backfill"
TITLE = "Backfill project/key ownership and drop global project slug constraint"


def _admin_id(ctx) -> str | None:
    row = ctx.fetch_one(
        "SELECT id::text AS id FROM fg_users "
        "WHERE is_admin = true AND is_active = true "
        "ORDER BY created_at, id LIMIT 1"
    )
    return row["id"] if row else None


def precondition(ctx) -> str | None:
    if ctx.dialect == "sqlite":
        return None
    if not ctx.column_exists("fg_projects", "owner_user_id"):
        return "schema 0015_tenant_scoping is not applied yet (fg_projects.owner_user_id missing)"
    if not ctx.column_exists("fg_agent_keys", "owner_user_id"):
        return "schema 0015_tenant_scoping is not applied yet (fg_agent_keys.owner_user_id missing)"
    idx = ctx.fetch_one(
        "SELECT 1 AS ok FROM pg_indexes WHERE schemaname = 'public' "
        "AND tablename = 'fg_projects' AND indexname = 'fg_projects_owner_slug_uk'"
    )
    if not idx:
        return "schema 0015_tenant_scoping is not applied yet (fg_projects_owner_slug_uk missing)"
    return None


def forward(ctx) -> str:
    if ctx.dialect == "sqlite":
        return "SQLite is single-owner; nothing to backfill"
    admin_id = _admin_id(ctx)
    proj_updated = 0
    key_updated = 0
    if admin_id:
        proj_updated = ctx.execute(
            "UPDATE fg_projects SET owner_user_id = %s WHERE owner_user_id IS NULL",
            (admin_id,),
        )
        key_updated = ctx.execute(
            "UPDATE fg_agent_keys SET owner_user_id = %s WHERE owner_user_id IS NULL",
            (admin_id,),
        )
    ctx.execute("ALTER TABLE fg_projects DROP CONSTRAINT IF EXISTS fg_projects_slug_key")
    if admin_id:
        return (
            f"assigned {proj_updated} project(s) and {key_updated} key(s) to admin {admin_id}; "
            "dropped global fg_projects_slug_key"
        )
    return "no admin user yet; dropped global fg_projects_slug_key"


def verify(ctx) -> None:
    if ctx.dialect == "sqlite":
        return None
    old_uk = ctx.fetch_one(
        "SELECT 1 AS ok FROM pg_constraint "
        "WHERE conrelid = 'fg_projects'::regclass AND conname = 'fg_projects_slug_key'"
    )
    if old_uk:
        raise AssertionError("fg_projects_slug_key still present after tenant backfill")
    if _admin_id(ctx):
        left_p = ctx.fetch_one("SELECT count(*) AS n FROM fg_projects WHERE owner_user_id IS NULL")
        left_k = ctx.fetch_one("SELECT count(*) AS n FROM fg_agent_keys WHERE owner_user_id IS NULL")
        if (left_p and left_p["n"]) or (left_k and left_k["n"]):
            raise AssertionError(
                f"unowned rows remain after backfill: projects={left_p}, keys={left_k}"
            )
