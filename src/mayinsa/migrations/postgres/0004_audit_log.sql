-- 0004_audit_log.sql
-- Append-only audit trail for destructive/irreversible actions (hard delete, forget).
-- Deliberately NO foreign key to fg_memories: the audit row must OUTLIVE the row it
-- records (a hard delete removes the memory but the audit entry remains).

CREATE TABLE IF NOT EXISTS fg_audit_log (
    id         bigserial PRIMARY KEY,
    memory_id  uuid NOT NULL,               -- no FK: survives the deletion it records
    action     text NOT NULL,               -- delete | forget_soft | ...
    actor      text,                        -- caller-provided identity tag (never a secret)
    detail     jsonb NOT NULL DEFAULT '{}',
    at         timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS fg_audit_memory ON fg_audit_log (memory_id);
CREATE INDEX IF NOT EXISTS fg_audit_at ON fg_audit_log (at DESC);
