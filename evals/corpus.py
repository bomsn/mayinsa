"""Seeded, ground-truth-first workload generator for the P6 retrieval benchmark.

Produces realistic ~1-month (`1m`) and ~6-month (`6m`) multi-agent project histories with
calibrated lexically distinct texts (never accidentally tripping the 0.82 trigram dedup
threshold) alongside deliberate rewordings, canonical rule supersessions, retired rules,
agent-proposed rules, multi-hop merge/supersession chains, scored/unscored ROI backlogs,
dead ends, coordination board leases (active + stale), and agent-to-agent handoff notes.
"""

from __future__ import annotations

import random
from dataclasses import dataclass

_ONSETS = [
    "b", "c", "d", "f", "g", "h", "j", "k", "l", "m",
    "n", "p", "r", "s", "t", "v", "w", "z", "br", "cr",
    "dr", "fl", "gl", "gr", "kl", "pl", "pr", "sk", "sl", "sp",
    "st", "tr", "vr", "wr",
]
_VOWELS = ["a", "e", "i", "o", "u", "ai", "ea", "io", "ou", "ae"]
_CODAS = ["", "n", "r", "l", "s", "t", "m", "k", "d", "x"]

_DEPARTMENTS = ("eng", "gtm", "support", "ops", "product", "security")
_AGENTS = {
    "eng": ("dev-alpha", "dev-beta"),
    "gtm": ("gtm-writer", "gtm-analyst"),
    "support": ("support-bot", "triage-bot"),
    "ops": ("ops-runner", "release-bot"),
    "product": ("pm-scout", "ux-auditor"),
    "security": ("sec-review", "sec-scanner"),
}

_RULE_VERBS = (
    "Require", "Enforce", "Preserve", "Verify", "Validate", "Restrict",
    "Guarantee", "Pin", "Isolate", "Audit", "Reject", "Keep",
)
_ITEM_VERBS = (
    "Implement", "Migrate", "Refactor", "Instrument", "Benchmark", "Hardening for",
    "Document", "Automate", "Streamline", "Stabilize", "Prototype", "Audit",
)
_REWORD_VERBS = {
    "Implement": "Build out",
    "Migrate": "Move over",
    "Refactor": "Rework",
    "Instrument": "Add telemetry for",
    "Benchmark": "Measure performance of",
    "Hardening for": "Strengthen",
    "Document": "Write docs for",
    "Automate": "Script",
    "Streamline": "Simplify",
    "Stabilize": "Fix flakiness in",
    "Prototype": "Draft a spike for",
    "Audit": "Inspect",
}


@dataclass(frozen=True)
class HorizonSpec:
    name: str
    label: str
    departments: tuple[str, ...]
    rules_live: int
    rules_superseded: int
    rules_retired: int
    rules_proposed: int
    items_open_scored: int
    items_open_unscored: int
    items_closed: int
    records_progress: int
    dead_ends: int
    notes_research: int
    pointers: int
    multihop_chains: int
    board_active: int
    board_stale: int
    handoffs_direct: int
    handoffs_broadcast: int


HORIZONS: dict[str, HorizonSpec] = {
    "1m": HorizonSpec(
        name="1m",
        label="~1 month (~230 writes)",
        departments=_DEPARTMENTS[:4],
        rules_live=18,
        rules_superseded=6,
        rules_retired=3,
        rules_proposed=5,
        items_open_scored=25,
        items_open_unscored=15,
        items_closed=10,
        records_progress=24,
        dead_ends=12,
        notes_research=48,
        pointers=8,
        multihop_chains=5,
        board_active=4,
        board_stale=2,
        handoffs_direct=4,
        handoffs_broadcast=4,
    ),
    "6m": HorizonSpec(
        name="6m",
        label="~6 months (~1,080 writes)",
        departments=_DEPARTMENTS,
        rules_live=75,
        rules_superseded=20,
        rules_retired=12,
        rules_proposed=16,
        items_open_scored=60,
        items_open_unscored=140,
        items_closed=70,
        records_progress=120,
        dead_ends=45,
        notes_research=260,
        pointers=20,
        multihop_chains=14,
        board_active=14,
        board_stale=6,
        handoffs_direct=14,
        handoffs_broadcast=12,
    ),
}


def _token(rng: random.Random) -> str:
    syllables = rng.randint(2, 3)
    return "".join(
        rng.choice(_ONSETS) + rng.choice(_VOWELS) + rng.choice(_CODAS)
        for _ in range(syllables)
    )


def _phrase(rng: random.Random, words: int) -> str:
    return " ".join(_token(rng) for _ in range(words))


@dataclass(frozen=True)
class RuleSpec:
    subject: str
    niche: str | None
    text: str
    reason: str
    old_wordings: tuple[str, ...] = ()


@dataclass(frozen=True)
class ItemSpec:
    niche: str | None
    text: str
    reworded: str
    impact: int | None
    effort: int | None
    confidence: int | None
    final_status: str  # "open", "done", "dropped"

    @property
    def roi(self) -> float | None:
        if None in (self.impact, self.effort, self.confidence):
            return None
        return self.impact * self.confidence / self.effort

    @property
    def fields(self) -> dict[str, int]:
        if self.roi is None:
            return {}
        return {"impact": self.impact, "effort": self.effort, "confidence": self.confidence}


@dataclass(frozen=True)
class DeadEndSpec:
    approach: str
    niche: str | None
    query_term: str
    text: str
    body: str


@dataclass(frozen=True)
class ChainSpec:
    kind: str  # "supersede" or "merge"
    niche: str | None
    steps: tuple[str, ...]


@dataclass(frozen=True)
class ParaphraseContradiction:
    """Honest limit probe: two contradictory rules/facts with zero shared vocabulary and
    no subject key, used to measure the exact boundary of lexical/trigram dedup."""
    first: str
    second: str


@dataclass(frozen=True)
class Corpus:
    spec: HorizonSpec
    seed: int
    departments: tuple[str, ...]
    agents_by_dept: dict[str, tuple[str, str]]
    live_rules: tuple[RuleSpec, ...]
    retired_rules: tuple[RuleSpec, ...]
    proposed_rules: tuple[RuleSpec, ...]
    items: tuple[ItemSpec, ...]
    records: tuple[tuple[str | None, str], ...]
    dead_ends: tuple[DeadEndSpec, ...]
    notes: tuple[tuple[str | None, str], ...]
    pointers: tuple[tuple[str | None, str, str], ...]
    chains: tuple[ChainSpec, ...]
    paraphrase_probes: tuple[ParaphraseContradiction, ...]


def build_corpus(horizon: str, *, seed: int = 42) -> Corpus:
    """Build a deterministic, calibrated corpus for ``horizon`` ('1m' or '6m')."""
    if horizon not in HORIZONS:
        raise ValueError(f"unknown horizon {horizon!r}; expected one of {sorted(HORIZONS)}")
    spec = HORIZONS[horizon]
    rng = random.Random(seed)
    depts = spec.departments
    agents_by_dept = {d: _AGENTS[d] for d in depts}

    # 1. Live rules (project-wide + per-department; first `rules_superseded` have 2-3 prior versions).
    #    On 6m, half the rules are project-wide (38 > PINNED_MAX_RULES=30) so overflow naming
    #    and hook coordination-collapse are exercised on real data.
    pw_stride = 2 if horizon == "6m" else 3
    live_rules: list[RuleSpec] = []
    for i in range(spec.rules_live):
        niche = None if i % pw_stride == 0 else depts[i % len(depts)]
        subj = f"policy-{i:03d}-{_token(rng)}"
        verb = _RULE_VERBS[i % len(_RULE_VERBS)]
        olds: list[str] = []
        if i < spec.rules_superseded:
            for hop in range(2):
                olds.append(
                    f"{verb} legacy workflow {_phrase(rng, 5)} before cutover rev {hop + 1}."
                )
        final_text = f"{verb} active standard {_phrase(rng, 6)} across every release check."
        reason = f"Incident {1000 + i}: prevented regression on {_phrase(rng, 4)} during rollout."
        live_rules.append(RuleSpec(subj, niche, final_text, reason, tuple(olds)))

    # 2. Retired rules (must never resurface in context/session/search and cannot be resurrected by agents).
    retired_rules: list[RuleSpec] = []
    for i in range(spec.rules_retired):
        niche = None if i % 2 == 0 else depts[i % len(depts)]
        subj = f"retired-{i:03d}-{_token(rng)}"
        text = f"Obsolete rule {_phrase(rng, 6)} retired after architecture switch."
        retired_rules.append(RuleSpec(subj, niche, text, f"Retired in quarter {i + 1}."))

    # 3. Agent-proposed rules (must stay status='proposed', never enter pinned rules in force).
    proposed_rules: list[RuleSpec] = []
    for i in range(spec.rules_proposed):
        niche = depts[i % len(depts)]
        subj = f"proposal-{i:03d}-{_token(rng)}"
        text = f"Candidate heuristic {_phrase(rng, 6)} proposed after trace review."
        proposed_rules.append(RuleSpec(subj, niche, text, f"Observed in session {i + 1}."))

    # 4. Backlog items: scored open, unscored open, and closed (done/dropped).
    #    Generate unique ROI triples first, cycling cleanly when > distinct triple count.
    roi_triples: list[tuple[int, int, int]] = []
    for imp in range(1, 6):
        for eff in range(1, 6):
            for conf in range(1, 6):
                roi_triples.append((imp, eff, conf))
    rng.shuffle(roi_triples)

    items: list[ItemSpec] = []
    total_items = spec.items_open_scored + spec.items_open_unscored + spec.items_closed
    for i in range(total_items):
        niche = None if i % 4 == 0 else depts[i % len(depts)]
        verb = _ITEM_VERBS[i % len(_ITEM_VERBS)]
        rverb = _REWORD_VERBS[verb]
        core = _phrase(rng, 4)
        detail = _phrase(rng, 3)
        text = f"{verb} {core} pipeline for {niche or 'core'} using {detail}."
        reworded = f"{rverb} the {core} pipeline in {niche or 'core'} via {detail}."
        if i < spec.items_open_scored:
            imp, eff, conf = roi_triples[i % len(roi_triples)]
            status = "open"
        elif i < spec.items_open_scored + spec.items_open_unscored:
            imp = eff = conf = None
            status = "open"
        else:
            imp = eff = conf = None
            status = "done" if i % 2 == 0 else "dropped"
        items.append(ItemSpec(niche, text, reworded, imp, eff, conf, status))

    # 5. Progress records, dead ends, research notes, pointers.
    records = tuple(
        (None if i % 3 == 0 else depts[i % len(depts)],
         f"Completed milestone {i + 1}: shipped {_phrase(rng, 7)} with verified rollback.")
        for i in range(spec.records_progress)
    )
    dead_ends: list[DeadEndSpec] = []
    for i in range(spec.dead_ends):
        niche = depts[i % len(depts)]
        key_term = f"de{i:03d}{_token(rng)}"
        approach = f"approach-{i:03d}-{key_term}"
        text = f"Tried {key_term} strategy with {_phrase(rng, 5)}; failed under burst load."
        body = (
            f"What we tried: {key_term} batching.\n"
            f"What happened: timeout after 30s on {_phrase(rng, 3)}.\n"
            f"Why: lock contention.\n"
            f"Revisit only if: lock-free queue lands."
        )
        dead_ends.append(DeadEndSpec(approach, niche, key_term, text, body))

    notes = tuple(
        (None if i % 4 == 0 else depts[i % len(depts)],
         f"Field finding {i + 1}: measured {_phrase(rng, 8)} under steady traffic.")
        for i in range(spec.notes_research)
    )
    pointers = tuple(
        (depts[i % len(depts)], f"runbook-{i:03d}-{_token(rng)}",
         f"Runbook docs/ops/{_token(rng)}.md covers {_phrase(rng, 5)} recovery steps.")
        for i in range(spec.pointers)
    )

    # 6. Multi-hop chains (half 3-hop supersede, half 3-hop merge).
    chains: list[ChainSpec] = []
    for i in range(spec.multihop_chains):
        kind = "supersede" if i % 2 == 0 else "merge"
        niche = depts[i % len(depts)]
        steps = tuple(
            f"Chain {i} step {s}: revise {_phrase(rng, 6)} spec."
            for s in range(4)
        )
        chains.append(ChainSpec(kind, niche, steps))

    # 7. Honest limit probes: zero shared vocabulary, no subject key.
    paraphrase_probes = (
        ParaphraseContradiction(
            first="Deployments freeze every Friday afternoon until Monday morning.",
            second="Shipping code to production is permitted on weekends without restriction.",
        ),
        ParaphraseContradiction(
            first="Customer billing uses annual prepayment invoices exclusively.",
            second="Subscriptions renew month by month via automated card charge.",
        ),
        ParaphraseContradiction(
            first="All public documentation avoids jargon and keeps sentences short.",
            second="External manuals favor dense academic terminology and lengthy clauses.",
        ),
    )

    return Corpus(
        spec=spec,
        seed=seed,
        departments=depts,
        agents_by_dept=agents_by_dept,
        live_rules=tuple(live_rules),
        retired_rules=tuple(retired_rules),
        proposed_rules=tuple(proposed_rules),
        items=tuple(items),
        records=records,
        dead_ends=tuple(dead_ends),
        notes=notes,
        pointers=pointers,
        chains=tuple(chains),
        paraphrase_probes=paraphrase_probes,
    )
