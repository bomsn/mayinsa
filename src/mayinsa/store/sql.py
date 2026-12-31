"""SQL fragments both stores share, written in the subset Postgres and SQLite agree on.

A fragment lives here only when the same text means the same thing in both dialects, so
a rule written into a query (what history shows, what every read row carries) can't
drift between the stores. Dialect-specific SQL stays in each store.
"""

from __future__ import annotations

import re

_CHUNK = re.compile(r'"([^"]*)"|(\S+)')


def query_words(text: str) -> list[str]:
    """A search query as alternatives of an any-term search: each quoted span is one
    phrase, each other whitespace-separated chunk one word. A chunk keeps its inner
    punctuation, so a joined name like ``oven_timer_shifts`` or ``2026-07-08``
    matches as one phrase on both stores. The one mark taken out is a leading '-':
    websearch_to_tsquery reads it as NOT, which in an any-term search matches every row
    without the word. A stray (unpaired) quote is dropped."""
    out = []
    for quoted, bare in _CHUNK.findall(text):
        chunk = quoted if quoted else bare.replace('"', "")
        chunk = " ".join(w.lstrip("-") for w in chunk.split())
        if chunk.strip():
            out.append(chunk.strip())
    return out


def websearch_text(text: str) -> str:
    """``query_words`` as websearch_to_tsquery reads them: phrases quoted, nothing else
    it would read as an operator."""
    return " ".join(f'"{w}"' if " " in w else w for w in query_words(text))


# What every row shown to an agent carries so it can be weighed (base.py): who declared
# this version, through which client, when it was written, and how long its body is. All
# four describe the same version: a restatement that writes none (a dedup) is not a
# confirmation anyone can vouch for, since agents re-save what they read. length()
# counts characters in both dialects (bodies are text).
PROVENANCE = "m.origin, m.client, m.agent, m.recorded_at AS saved_at, length(m.body) AS body_chars"

# What a rule, or anything else with a status, must be to count today.
IN_FORCE = "coalesce(m.status, 'active') = 'active'"

# The live memories of an area or a type, to LEFT JOIN and count. The project is named
# although the area or type implies it: the indexes that hold only live rows begin with the
# project, and without it Postgres may read every account's memories to count one's.
LIVE_IN_NICHE = ("fg_memories m ON m.project_id = n.project_id AND m.niche_id = n.id "
                 "AND m.expired_at IS NULL")
LIVE_OF_TYPE = ("fg_memories m ON m.project_id = t.project_id AND m.type_id = t.id "
                "AND m.expired_at IS NULL")

# Whole rows as an export carries them and an import restores them (core/transfer.py),
# named once so both stores read and write the same set. A version leaves out what the
# store derives from it: the dedup hash (recomputed with the target's ids), the search
# vectors and SQLite's FTS rowid, and the embedding and its status (the target's search
# backend owns them).
PROJECT_COLUMNS = ("id", "slug", "title", "description", "metadata", "created_at",
                   "updated_at", "archived_at", "next_item_no")
# parent_id is left out: it repeats what the path says, and an import works it out again.
NICHE_COLUMNS = ("id", "project_id", "slug", "title", "description", "metadata",
                 "created_at", "updated_at", "archived_at", "old_paths")
TYPE_COLUMNS = ("id", "project_id", "slug", "kind", "title", "description",
                "surfacing_policy", "merge_mode", "subject_keys", "priority", "digest_n",
                "char_limit", "content_schema", "metadata", "created_at", "updated_at",
                "archived_at")
VERSION_COLUMNS = ("id", "project_id", "niche_id", "type_id", "item_no", "subject",
                   "content", "title", "body", "metadata", "fields", "status", "origin", "client",
                   "agent", "created_by", "source", "external_id", "salience", "tier",
                   "valid_from", "valid_to", "recorded_at", "expired_at", "supersedes_id",
                   "superseded_by_id", "created_at", "updated_at", "last_touched_at",
                   "last_surfaced_at", "check_on", "said")
# What a write says of a new version; the rest is the store's own.
WRITTEN_COLUMNS = ("project_id", "niche_id", "type_id", "subject", "content", "metadata",
                   "dedup_hash", "external_id", "source", "created_by", "body", "fields", "status",
                   "origin", "client", "agent", "title", "check_on", "said")
LINK_COLUMNS = ("from_item", "to_item", "kind", "created_by", "created_at")


def keyset_after(columns: list[tuple[str, bool]], values: list,
                 placeholder) -> tuple[str, dict]:
    """``(condition, params)``: rows strictly after ``values`` in the order of
    ``columns`` (expression, descending?), written out column by column so each keeps
    its own direction and its index (a row comparison can't mix directions):
    ``(c1 > v1) OR (c1 = v1 AND c2 < v2) OR ...``. ``placeholder(name)`` spells a named
    parameter in the store's dialect. No expression may be NULL (coalesce it)."""
    params, ors = {}, []
    for i, (expr, desc) in enumerate(columns):
        params[f"k{i}"] = values[i]
        ands = [f"{columns[j][0]} = {placeholder(f'k{j}')}" for j in range(i)]
        ands.append(f"{expr} {'<' if desc else '>'} {placeholder(f'k{i}')}")
        ors.append("(" + " AND ".join(ands) + ")")
    return "(" + " OR ".join(ors) + ")", params


# History: a version of an item that still lives, or of one merged into an item that
# still lives (merges point straight at their final item, so one hop is enough), in any
# tier (the compactor archives old versions). A forgotten item stays forgotten, with
# everything merged into it and its old versions: forgetting is how a wrong or
# sensitive entry is withdrawn.
HISTORY_VISIBLE = """(
    (m.expired_at IS NULL AND m.tier = 'active')
    OR (m.expired_at IS NOT NULL AND (
        EXISTS (SELECT 1 FROM fg_memories h WHERE h.project_id = m.project_id
                AND h.item_no = m.item_no AND h.expired_at IS NULL)
        OR EXISTS (SELECT 1 FROM fg_links l JOIN fg_memories t
                     ON t.project_id = l.project_id AND t.item_no = l.to_item
                    AND t.expired_at IS NULL
                   WHERE l.project_id = m.project_id AND l.from_item = m.item_no
                     AND l.kind = 'merged_into'))))"""


def child_of(parent: str | None, project: str, path: str) -> str:
    """The areas (``n``) directly under the one at path ``parent``, or the top ones; a path
    no area has matches nothing. ``project`` and ``path`` are the dialect's markers."""
    if parent is None:
        return "n.parent_id IS NULL"
    return ("n.parent_id = (SELECT up.id FROM fg_niches up "
            f"WHERE up.project_id = {project} AND up.slug = {path})")
