-- 0011_agent_identity.sql
-- Additive schema stage for F1 (agent identity): records which named agent wrote each
-- memory version. NULL for human/unnamed/pre-F1 rows. Existing builds ignore the new
-- column across the deploy window.

ALTER TABLE fg_memories ADD COLUMN IF NOT EXISTS agent text;

CREATE INDEX IF NOT EXISTS fg_agent_live
    ON fg_memories (project_id, agent, recorded_at DESC)
    WHERE expired_at IS NULL AND agent IS NOT NULL;
