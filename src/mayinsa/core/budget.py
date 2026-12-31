"""Token-budget trimming for the context pack.

Rules in force (pinned) have their own caps and never share the budget. A project's
rules and the global rules (the user's cross-project preferences) are capped apart, the
way layered instruction systems give the user level its own allowance (Windsurf's global
rules file, Codex's instructions outside the project-doc budget), so neither layer can
crowd out the other. Within a cap rules go in most important first; one that doesn't fit
in full is named by its title instead, while smaller ones after it still go in. A rule
costs its whole line as an agent reads it (number, type, niche, text and provenance), so
the rules a pack prints stay within what a session-start hook may print.

The budget belongs to what sits beside the rules, so they can never starve it: digest
blocks (each whole, else its head), then references, then hint matches. Every entry
costs what its line costs in the compact text an agent reads (``render``).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from ..models import DigestBlock, MemoryItem, RuleTitle
from . import hygiene, render
from .ranking import estimate_tokens


@dataclass(frozen=True)
class TitleRoom:
    """The room for rules named by title: ``each`` characters of a title at most, ``total``
    for all of their lines, measured the way the output is (characters, or bytes of UTF-8
    where a client counts those)."""

    each: int = hygiene.TITLE_MAX_CHARS
    total: int = 15_000
    measure: Callable[[str], int] = len


@dataclass
class Named:
    """The rules in force that a pack has no room to show in full."""

    titles: list[RuleTitle] = field(default_factory=list)
    unnamed: int = 0  # the project's own, past even the room for titles
    unnamed_global: int = 0


@dataclass
class TrimResult:
    pinned: list[MemoryItem]  # the project's rules shown, then the global ones
    held: list[MemoryItem]  # the project's rules in force that a cap left out
    global_held: list[MemoryItem]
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


def cap_pinned(pinned: list[MemoryItem], *, max_rules: int,
               max_chars: int) -> tuple[list[MemoryItem], list[MemoryItem]]:
    """(shown in full, held back). Order is kept in both lists; ``max_chars`` counts each
    rule's rendered line with its line break."""
    shown: list[MemoryItem] = []
    held: list[MemoryItem] = []
    chars = 0
    for item in pinned:
        if len(shown) >= max_rules or chars + rule_chars(item) > max_chars:
            held.append(item)
        else:
            shown.append(item)
            chars += rule_chars(item)
    return shown, held


def _titles(rules: list[MemoryItem], room: int, how: TitleRoom) -> tuple[list[RuleTitle], int]:
    """As many titles as fit, most important first, and the room they took."""
    out: list[RuleTitle] = []
    used = 0
    for rule in rules:
        title = render.rule_title(rule, how.each)
        cost = how.measure(render.title_line(title)) + 1  # + the line break
        if used + cost > room:
            break
        out.append(title)
        used += cost
    return out, used


def name_held(held: list[MemoryItem], global_held: list[MemoryItem], how: TitleRoom) -> Named:
    """Every rule without room in full, by title. Past the room for titles the rest are
    counted; the global rules keep up to a third of it, so neither layer hides the other."""
    kept = _titles(global_held, how.total // 3, how)[1]
    own, used = _titles(held, how.total - kept, how)
    glob, _ = _titles(global_held, how.total - used, how)
    return Named(own + glob, len(held) - len(own), len(global_held) - len(glob))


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
    shown, held = cap_pinned(pinned, max_rules=max_rules, max_chars=max_chars)
    g_shown, g_held = cap_pinned(global_pinned or [], max_rules=global_max_rules,
                                 max_chars=global_max_chars)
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

    return TrimResult(shown + g_shown, held, g_held, kept_digests, kept_refs, kept_matches,
                      budget - remaining, truncated)
