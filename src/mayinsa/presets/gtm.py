"""Go-to-market preset: taxonomy for brand rules, content ledger, outreach, and claims.

Types and niche paths are pre-seeded so GTM workflows work immediately without
``create_missing``.
"""

from __future__ import annotations

from . import Preset, TypeDef
from .default import DECISION_BODY

LEDGER = "content-ledger"
LEDGER_FIELDS = ("date", "platform", "identity", "lever", "topic", "claim", "number",
                 "link_placement", "outcome")

PRESET = Preset(
    name="gtm",
    description="Go-to-market: brand rules, a per-post content ledger, claims, outreach, blog.",
    types=(
        TypeDef("banned-terms", "rule", "Banned terms",
                "PROJECT-WIDE (niche=null). A word/phrase never to use publicly + the approved "
                "replacement. One row per term.",
                subject_keys=("term",), priority=100, char_limit=240),
        TypeDef("brand-voice", "rule", "Brand voice",
                "PROJECT-WIDE (niche=null). How we write: pronoun, tone, evidence discipline. "
                "One canonical row per aspect.",
                subject_keys=("aspect",), priority=95, char_limit=400),
        TypeDef("positioning", "rule", "Positioning",
                "PROJECT-WIDE (niche=null). Locked positioning / value-prop statement per topic "
                "(current truth).",
                subject_keys=("topic",), priority=90, char_limit=400),
        TypeDef("cta-rules", "rule", "CTA rules",
                "PROJECT-WIDE or per-area. Allowed CTAs, allowed URLs, and link-placement rules. "
                "One row per rule.",
                subject_keys=("rule",), priority=85, char_limit=300),
        TypeDef("hard-decisions", "rule", "Hard decisions",
                "PROJECT-WIDE or per-area. A locked strategy decision per topic (current truth; "
                "supersede to change it). " + DECISION_BODY,
                subject_keys=("topic",), priority=80, char_limit=400),
        TypeDef("blog-index", "record", "Blog index",
                "Under niche=blog. One row per PUBLISHED post: title + core idea + url + date. "
                "Dedup target for new ideas.",
                priority=65, digest_n=12,
                content_schema={"fields": ["title", "idea", "url", "date"]}),
        TypeDef(LEDGER, "record", "Content ledger",
                "Under niche=gtm/<platform>. One SHIPPED item per row: what we posted, where, "
                "the claim, the outcome. Not method.",
                priority=60, digest_n=8,
                content_schema={"fields": list(LEDGER_FIELDS),
                                "dedup_keys": ["date", "platform", "claim"]}),
        TypeDef("outreach-log", "record", "Outreach log",
                "Under niche=gtm/earned-placement. One earned-placement touch per row: target, "
                "asset, touch#, status, url.",
                priority=58, digest_n=8,
                content_schema={"fields": ["date", "target", "asset", "touch", "status", "url"],
                                "dedup_keys": ["date", "target", "asset"]}),
        TypeDef("progress", "record", "Progress",
                "Per project or area. What shipped and what is in flight. A durable status "
                "fact, not chat narration.",
                priority=55),
        TypeDef("claims", "note", "Claims",
                "Standalone factual claims/numbers we have published (the drift-check target "
                "for search_memory with include_superseded=true).",
                priority=45),
        TypeDef("research-notes", "note", "Research notes",
                "Long-tail durable findings, surfaced only on a matching hint. Self-contained: "
                "readable with no chat context.",
                priority=40),
        TypeDef("skill-pointer", "pointer", "Skill pointer",
                "Reference only. Points at the reusable skill/runbook where METHOD lives. Do not "
                "store method as memory.",
                subject_keys=("name",), priority=30, char_limit=200),
    ),
    niches=("gtm/reddit", "gtm/linkedin", "gtm/x", "gtm/facebook", "gtm/hackernews",
            "gtm/earned-placement", "blog"),
    claim_types=("claims", LEDGER, "blog-index"),
    drift_hint=("Before finalizing a claim or post idea, check what was already said: "
                "search_memory(project, query=<topic>, include_superseded=true)."),
    decision_types=("hard-decisions",),
)
