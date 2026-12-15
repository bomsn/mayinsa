"""Token-budget trimming for the context pack.

Rules in force (pinned) have their own caps and never share the budget. A project's
rules and the global rules (the user's cross-project preferences) are capped apart, the
way layered instruction systems give the user level its own allowance (Windsurf's global
rules file, Codex's instructions outside the project-doc budget), so neither layer can
crowd out the other. Within a cap rules go in most important first; one that doesn't fit
is held back (and named by the pack) while smaller ones after it still go in. A rule
costs its whole line as an agent reads it (number, type, niche, text and provenance), so
the rules a pack prints stay within what a session-start hook may print.

The budget belongs to what sits beside the rules, so they can never starve it: digest
blocks (each whole, else its head), then references, then hint matches. Every entry
costs what its line costs in the compact text an agent reads (``render``).
"""

from __future__ import annotations

from dataclasses import dataclass

from ..models import DigestBlock, MemoryItem
from . import render
from .ranking import estimate_tokens

# Why a rule was held back: the pack reports the cap that actually bit.
RULE_CAP = "rules"
CHAR_CAP = "characters"
GLOBAL_RULE_CAP = "global rules"
GLOBAL_CHAR_CAP = "global characters"


@dataclass
class TrimResult:
    pinned: list[MemoryItem]  # the project's rules shown, then the global ones
    held_back: list[MemoryItem]  # rules in force a cap left out, in the same order
    held_by: set[str]  # which caps held them back
    digests: list[DigestBlock]
    references: list[MemoryItem]
    matches: list[MemoryItem]
    used_tokens: int  # of the budget: records, references and matches
    truncated: bool  # records, references or matches were trimmed


def line_tokens(item: MemoryItem, *, show_type: bool = True) -> int:
    return estimate_tokens(render.pack_line(item, show_type=show_type)) + 1  # + newline


def _section_tokens(header: str) -> int:
    return estimate_tokens(header) + 2  # + the blank line before it


def _header_tokens(block: DigestBlock) -> int:
    return _section_tokens(render.digest_header(block))


def rule_chars(item: MemoryItem) -> int:
    """What a rule costs a character cap: its rendered line and the line break."""
    return len(render.pack_line(item, rule=True)) + 1


def cap_pinned(pinned: list[MemoryItem], *, max_rules: int, max_chars: int,
               rule_cap: str = RULE_CAP, char_cap: str = CHAR_CAP,
               ) -> tuple[list[MemoryItem], list[MemoryItem], set[str]]:
    """(shown, held back, the caps that held rules back). Order is kept in both lists;
    ``max_chars`` counts each rule's rendered line with its line break."""
    shown: list[MemoryItem] = []
    held: list[MemoryItem] = []
    held_by: set[str] = set()
    chars = 0
    for item in pinned:
        if len(shown) >= max_rules:
            held.append(item)
            held_by.add(rule_cap)
        elif chars + rule_chars(item) > max_chars:
            held.append(item)
            held_by.add(char_cap)
        else:
            shown.append(item)
            chars += rule_chars(item)
    return shown, held, held_by


def apply(
    *,
    pinned: list[MemoryItem],
    digests: list[DigestBlock],
    references: list[MemoryItem],
    matches: list[MemoryItem],
    budget: int,
    max_rules: int,
    max_chars: int,
    global_pinned: list[MemoryItem] | None = None,
    global_max_rules: int = 15,
    global_max_chars: int = 4000,
    hint: str | None = None,
) -> TrimResult:
    truncated = False
    shown, held, held_by = cap_pinned(pinned, max_rules=max_rules, max_chars=max_chars)
    g_shown, g_held, g_by = cap_pinned(global_pinned or [], max_rules=global_max_rules,
                                       max_chars=global_max_chars, rule_cap=GLOBAL_RULE_CAP,
                                       char_cap=GLOBAL_CHAR_CAP)
    remaining = budget

    # Digests: keep each block whole while it fits, else keep its head. A block that
    # overflows must not end the loop -- a later, smaller block can still fit, and
    # dropping it would hide that whole activity from the agent.
    kept_digests: list[DigestBlock] = []
    for block in digests:
        costs = [line_tokens(i, show_type=False) for i in block.items]
        cost = _header_tokens(block) + sum(costs)
        if cost <= remaining:
            kept_digests.append(block)
            remaining -= cost
            continue
        trimmed_items: list[MemoryItem] = []
        running = 0
        for item, c in zip(block.items, costs, strict=True):
            head = _header_tokens(DigestBlock(type=block.type, n=len(trimmed_items) + 1,
                                              total=block.total, items=[]))
            if head + running + c > remaining:
                truncated = True
                break
            trimmed_items.append(item)
            running += c
        if trimmed_items:
            kept = DigestBlock(type=block.type, n=len(trimmed_items), total=block.total,
                               items=trimmed_items)
            kept_digests.append(kept)
            remaining -= _header_tokens(kept) + running
        else:
            truncated = True

    kept_refs: list[MemoryItem] = []
    for item in references:
        c = line_tokens(item) + (0 if kept_refs else _section_tokens(render.REFERENCES_HEADER))
        if c <= remaining:
            kept_refs.append(item)
            remaining -= c
        else:
            truncated = True

    # matches go first under pressure, but are included while room remains
    kept_matches: list[MemoryItem] = []
    for item in matches:
        c = line_tokens(item) + (0 if kept_matches
                                 else _section_tokens(render.matches_header(hint)))
        if c <= remaining:
            kept_matches.append(item)
            remaining -= c
        else:
            truncated = True

    return TrimResult(shown + g_shown, held + g_held, held_by | g_by, kept_digests, kept_refs,
                      kept_matches, budget - remaining, truncated)
