-- 0017_hot_indexes.sql
-- Partial active-tier GIN indexes so live search, trigram near-dup checks, and
-- metadata queries scan only active, un-expired rows rather than archived history.

CREATE INDEX IF NOT EXISTS fg_trgm_active
    ON fg_memories USING gin (content gin_trgm_ops)
    WHERE expired_at IS NULL AND tier = 'active';

CREATE INDEX IF NOT EXISTS fg_tsv_active
    ON fg_memories USING gin (search_tsv)
    WHERE expired_at IS NULL AND tier = 'active';

CREATE INDEX IF NOT EXISTS fg_meta_active
    ON fg_memories USING gin (metadata jsonb_path_ops)
    WHERE expired_at IS NULL AND tier = 'active';
