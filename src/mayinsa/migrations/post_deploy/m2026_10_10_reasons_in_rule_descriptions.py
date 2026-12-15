"""Rule types say a rule's reason goes in its body; no type names a retired tool.

The catalog shows each type's description to the agent deciding where a write goes, so
that is where an agent learns what a rule should carry. The reason behind a rule is what
later sessions lose first, and the summary (at most 400 characters, always loaded) has no
room for it; the body does, and a pack marks a rule with a stored reason ``+why``. This
release's presets say so for new projects. Existing projects got their rule types from
the seed migrations or an earlier preset, whose text can't change in place (applied
migrations are checksummed), so this adds the sentence to those types here. The GTM
claims type's description still sent agents to ``find_claims``, a deprecated alias, so
it names the tool that replaced it.

Only a description still exactly as the system wrote it is changed: one the user wrote or
edited is theirs and stays as it is. The texts are frozen here, so this migration means
the same thing whenever it runs.
"""

from __future__ import annotations

ID = "2026_10_10_reasons_in_rule_descriptions"
TITLE = "Rule types ask for the rule's reason in its body; types name current tools"

_PREFERENCE_BODY = "Body: the user's reason, when they gave one."
_DECISION_BODY = ("Body: why (reasons and constraints), the options rejected and why, and "
                  "what would reopen it.")

# (type slug, its kind, the description as the system wrote it, the new description)
_REWRITES: tuple[tuple[str, str, str, str], ...] = (
    # 0006_seed_global: the user's cross-project preferences
    ("preference", "rule",
     "Cross-project working preference that ALWAYS applies (how the operator likes things "
     "done, house rules). Surfaces in every project. One canonical row per aspect.",
     "Cross-project working preference that ALWAYS applies (how the operator likes things "
     "done, house rules). Surfaces in every project. One canonical row per aspect. "
     + _PREFERENCE_BODY),
    # the default preset before this release
    ("preference", "rule",
     "How the user wants things done in this project (style, tools, process). One rule per "
     "aspect; in force once the user states it.",
     "How the user wants things done in this project (style, tools, process). One rule per "
     "aspect; in force once the user states it. " + _PREFERENCE_BODY),
    ("decision", "rule",
     "A settled choice and its reason (scope, architecture, vendor). Current truth: to change "
     "it, update the item or supersede it.",
     "A settled choice (scope, architecture, vendor), current truth: to change it, update "
     "the item or supersede it. Summary: the choice in one line. " + _DECISION_BODY),
    # GTM preset rule descriptions before this release
    ("hard-decisions", "rule",
     "PROJECT-WIDE or per-area. A locked strategy decision per topic (current truth; "
     "supersede to change it).",
     "PROJECT-WIDE or per-area. A locked strategy decision per topic (current truth; "
     "supersede to change it). " + _DECISION_BODY),
    # 0003_seed_gtm_defaults
    ("hard-decisions", "rule",
     "Locked positioning / strategy decisions per topic (current truth).",
     "Locked positioning / strategy decisions per topic (current truth). " + _DECISION_BODY),
    # GTM preset rule descriptions before this release
    ("claims", "note",
     "Standalone factual claims/numbers we have published (the drift-check target for "
     "find_claims).",
     "Standalone factual claims/numbers we have published (the drift-check target for "
     "search_memory with include_superseded=true)."),
)


def precondition(ctx) -> str | None:
    if not ctx.column_exists("fg_types", "kind"):
        return "schema 0010_item_model is not applied yet"
    return None


def forward(ctx) -> str:
    changed = 0
    for slug, kind, old, new in _REWRITES:
        changed += ctx.execute(
            "UPDATE fg_types SET description = %s WHERE slug = %s AND kind = %s "
            "AND description = %s", (new, slug, kind, old))
    return f"{changed} type description(s) rewritten (reasons in body, current tool names)"


def verify(ctx) -> None:
    left = ctx.fetch_all(
        "SELECT t.slug, p.slug AS project FROM fg_types t JOIN fg_projects p "
        "ON p.id = t.project_id WHERE (t.slug, t.kind, t.description) IN ("
        + ", ".join(["(%s, %s, %s)"] * len(_REWRITES)) + ")",
        [v for slug, kind, old, _ in _REWRITES for v in (slug, kind, old)])
    if left:
        raise AssertionError(f"type descriptions still as the old text: {left}")
