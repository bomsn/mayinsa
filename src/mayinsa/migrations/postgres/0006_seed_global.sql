-- 0006_seed_global.sql
-- The GLOBAL project: cross-project memory that applies to EVERY project.
-- Universal infrastructure (not one project's data), so it is seeded here. Idempotent.
--
-- 'preference' memories (surfacing_policy=always) are merged into the pinned block of
-- EVERY project's context() call, so an operator preference written once ("prefer
-- evidence-first, ask before publishing") is never missed anywhere. 'pattern' and
-- 'note' surface on a matching hint. Write cross-cutting things to project='global'.

INSERT INTO fg_projects (slug, title, description)
VALUES ('global', 'Global',
        'Cross-project memory: preferences and patterns that apply to every project, '
        'plus a default open space for anything that does not belong to one project.')
ON CONFLICT (slug) DO NOTHING;

INSERT INTO fg_types
    (project_id, slug, title, description, surfacing_policy, merge_mode, subject_keys,
     priority, digest_n, char_limit, content_schema)
SELECT p.id, t.slug, t.title, t.description, t.surfacing_policy, t.merge_mode,
       t.subject_keys, t.priority, t.digest_n, t.char_limit, t.content_schema
FROM fg_projects p
CROSS JOIN (VALUES
    ('preference', 'Preference',
        'Cross-project working preference that ALWAYS applies (how the operator likes things done, house rules). Surfaces in every project. One canonical row per aspect.',
        'always', 'canonical', ARRAY['aspect'], 100, 5, 400, NULL::jsonb),
    ('pattern',    'Pattern',
        'Reusable cross-project pattern or heuristic, surfaced when a hint matches. Durable and self-contained; not tied to one project.',
        'on_query', 'log',     ARRAY[]::text[],  50, 5, NULL, NULL::jsonb),
    ('note',       'Note',
        'Default open space: any durable global fact that does not fit another type yet. Surfaced on a matching hint.',
        'on_query', 'log',     ARRAY[]::text[],  30, 5, NULL, NULL::jsonb)
) AS t(slug, title, description, surfacing_policy, merge_mode, subject_keys,
       priority, digest_n, char_limit, content_schema)
WHERE p.slug = 'global'
ON CONFLICT (project_id, slug) DO NOTHING;
