-- 0011_agent_identity.sql
-- Additive schema stage for F1 (agent identity): records which named agent wrote each
-- memory version. NULL for human/unnamed/pre-F1 rows.

ALTER TABLE fg_memories ADD COLUMN agent text;

CREATE INDEX fg_agent_live
    ON fg_memories (project_id, agent, recorded_at DESC)
    WHERE expired_at IS NULL AND agent IS NOT NULL;
