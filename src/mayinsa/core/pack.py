"""Pack assembly: turn what surfacing gathered into the ContextPack the agent reads.

Pure: no store, no I/O. What the pack SAYS (hints, catalog guidance, budget trims)
is decided here once, so every store produces the identical pack from the same rows.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from ..models import (
    BoardItem,
    Catalog,
    CatalogNiche,
    CatalogType,
    ContextMeta,
    ContextPack,
    ContextScope,
    DigestBlock,
    HandoffNote,
    MemoryItem,
)
from . import budget, render
from .ranking import estimate_tokens
from .refs import GLOBAL_SLUG


@dataclass
class Gathered:
    project: str
    niche_path: str | None
    type_filter: str | None
    hint: str | None
    budget_tokens: int
    is_global: bool
    missing_niche: str | None = None
    pinned: list[MemoryItem] = field(default_factory=list)  # this project's rules in force
    global_pinned: list[MemoryItem] = field(default_factory=list)  # global rules in force
    references: list[MemoryItem] = field(default_factory=list)
    digests: list[DigestBlock] = field(default_factory=list)
    matches: list[MemoryItem] = field(default_factory=list)
    child_niches: list[dict] = field(default_factory=list)  # slug, memories
    types: list[dict] = field(default_factory=list)  # slug, surfacing_policy, description, count
    child_pins: list[dict] = field(default_factory=list)  # slug, pins
    proposed: list[str] = field(default_factory=list)  # rules waiting for the user ('#n')
    open_items: int = 0  # the project's backlog: items still to do
    stale_items: int = 0  # ...of which untouched for STALE_AFTER_DAYS
    drift_hint: str | None = None  # the preset's check before publishing, when it applies
    count_hints: list[str] = field(default_factory=list)  # e.g. how many dead ends, how to check
    board: list[BoardItem] = field(default_factory=list)  # active coordination items (own cap)
    board_omitted: int = 0
    handoffs: list[HandoffNote] = field(default_factory=list)  # unread handoff notes (own cap)
    handoffs_omitted: int = 0




def _catalog(g: Gathered) -> Catalog:
    niches = [CatalogNiche(slug=r["slug"], memories=int(r["memories"])) for r in g.child_niches]
    # Types carry a description so the agent knows WHAT BELONGS WHERE (right placement).
    types = [CatalogType(slug=r["slug"], policy=r["surfacing_policy"], count=int(r["count"]),
                         description=r["description"], kind=r.get("kind"),
                         keys=list(r.get("subject_keys") or [])) for r in g.types]
    hints: list[str] = []
    if g.drift_hint:
        hints.append(g.drift_hint)
    hints += g.count_hints
    # "Never miss" is scope-relative: pinned memories in a CHILD niche aren't in this
    # pack. Advertise where they exist so the agent drills down instead of missing
    # niche-local constraints.
    if g.child_pins:
        summary = render.bounded_join([f"{r['slug']}({r['pins']})" for r in g.child_pins], ", ")
        hints.append(
            f"Pinned constraints exist in child niches not loaded here: {summary}. "
            f"Pass niche=<path> to load them before acting in that area."
        )
    elif niches:
        hints.append("Drill into a child niche with context(project, niche=<path>) for its full kit.")
    return Catalog(niches=niches, types=types, hints=hints)


# Labels say what a held-back rule is about; past this many characters the rest are named
# by number only, so a large rulebook can't turn the hint into a second rulebook.
HELD_LABEL_CHARS = 1500
# Proposals don't apply, so the pack only points at them: the first few, then a count.
PROPOSALS_NAMED = 20


def _held_names(held: list[MemoryItem], project: str, *, label_bytes: int | None = None,
                numbers: int | None = None) -> str:
    """Labels while they fit (``HELD_LABEL_CHARS`` characters, or ``label_bytes`` of
    UTF-8 where the output is measured in bytes), then the rest by number: all of them,
    or at most ``numbers`` and how many more of each layer, with the call that lists
    that layer (a project's list never shows the global rules)."""
    names, used = [], 0
    limit = HELD_LABEL_CHARS if label_bytes is None else label_bytes
    for i, item in enumerate(held):
        label = render.held_label(item)
        size = len(label) if label_bytes is None else len(label.encode("utf-8"))
        if used + size > limit:
            rest = [h.item or h.id for h in held[i:]]
            tail = (", ".join(rest) if numbers is None or len(rest) <= numbers
                    else _counted(rest, project, numbers))
            return "; ".join(names) + ("; and by number: " if names else "") + tail
        names.append(label)
        used += size + 2
    return "; ".join(names)


def _counted(rest: list[str], project: str, numbers: int) -> str:
    """``numbers`` of the held rules by number, the global ones keeping a third of them,
    then each layer's remainder counted with the call that lists it."""
    glob = [r for r in rest if r.startswith(f"{GLOBAL_SLUG}#")]
    own = [r for r in rest if not r.startswith(f"{GLOBAL_SLUG}#")]
    keep_global = min(len(glob), max(numbers // 3, numbers - len(own)))
    keep_own = min(len(own), numbers - keep_global)
    listed = own[:keep_own] + glob[:keep_global]
    more = []
    if len(own) > keep_own:
        more.append(f"{len(own) - keep_own} more of this project's "
                    f"(list(project=\"{project}\", kind=\"rule\") lists them)")
    if len(glob) > keep_global:
        more.append(f"{len(glob) - keep_global} more global ones "
                    f"(list(project=\"{GLOBAL_SLUG}\", kind=\"rule\") lists them)")
    return ", ".join(listed) + " and " + " and ".join(more)


def assemble(g: Gathered, *, max_rules: int, max_chars: int, global_max_rules: int = 15,
             global_max_chars: int = 4000, cap_reasons: dict[str, str] | None = None,
             held_label_bytes: int | None = None,
             held_numbers: int | None = None) -> ContextPack:
    """``cap_reasons`` names what held rules back where it isn't a configured cap (a
    session-start hook's output limit lowers the character caps), so nobody raises a
    setting that wouldn't help; ``held_label_bytes``/``held_numbers`` bound the names of
    held rules for output measured in bytes."""
    catalog = _catalog(g)
    trimmed = budget.apply(pinned=g.pinned, digests=g.digests, references=g.references,
                           matches=g.matches, budget=g.budget_tokens, hint=g.hint,
                           max_rules=max_rules, max_chars=max_chars,
                           global_pinned=g.global_pinned, global_max_rules=global_max_rules,
                           global_max_chars=global_max_chars)

    hints = ([g.missing_niche] if g.missing_niche else []) + list(catalog.hints)
    # A held-back rule still applies: name every one with its type and the start of its
    # text, so the agent can tell which may cover its task and read those before acting
    # instead of taking the pack as the whole rulebook, and say which cap held them so
    # an operator raises the right setting.
    held = trimmed.held_back
    if held:
        said = {budget.RULE_CAP: f"the project cap of {max_rules} rules (PINNED_MAX_RULES)",
                budget.CHAR_CAP: f"the project cap of {max_chars:,} characters "
                                 "(PINNED_MAX_CHARS)",
                budget.GLOBAL_RULE_CAP: f"the global cap of {global_max_rules} rules "
                                        "(PINNED_GLOBAL_MAX_RULES)",
                budget.GLOBAL_CHAR_CAP: f"the global cap of {global_max_chars:,} characters "
                                        "(PINNED_GLOBAL_MAX_CHARS)",
                **(cap_reasons or {})}
        reasons = [said[c] for c in (budget.RULE_CAP, budget.CHAR_CAP, budget.GLOBAL_RULE_CAP,
                                     budget.GLOBAL_CHAR_CAP) if c in trimmed.held_by]
        caps = " and ".join(dict.fromkeys(reasons))  # one cause named once
        names = _held_names(held, g.project, label_bytes=held_label_bytes,
                            numbers=held_numbers)
        hints.append(
            f"{len(held)} more rule(s) in force are not shown (this pack shows "
            f"{len(trimmed.pinned)}; {caps} held them back): "
            f"{names}. They apply all the same: read "
            f"the ones that may cover your task with get(items=[...], project=\"{g.project}\") "
            "before acting."
        )
    if g.proposed:
        named = ", ".join(g.proposed[:PROPOSALS_NAMED])
        more = len(g.proposed) - PROPOSALS_NAMED
        if more > 0:
            named += (f" and {more} more (list(project, kind='rule', status='proposed') "
                      "shows them all)")
        hints.append(
            f"{len(g.proposed)} proposed rule(s) await the user's confirmation and are not "
            f"in force: {named}. Ask the user; their restating one puts it "
            "in force."
        )
    if g.open_items:
        stale = f", {g.stale_items} stale" if g.stale_items else ""
        hints.append(f"Backlog: {g.open_items} open item(s){stale}; "
                     "list(project, kind='item') shows them all.")
    if not g.is_global and g.type_filter:
        hints.append(f"This pack is narrowed to type {g.type_filter!r}: other types and the "
                     "global rules (the user's cross-project preferences) are left out.")
    elif not g.is_global:
        hints.append(
            "Rules named global#n are the user's cross-project rules and apply here too; where "
            "one conflicts with a rule of this project, this project's rule wins. Save "
            "cross-project preferences and patterns to project='global'."
        )
    if trimmed.truncated:
        hints.append(f"Records or matches were trimmed to fit the budget ({g.budget_tokens} "
                     "tokens); pass a larger budget, a type, or a niche to see more.")

    returned = (len(trimmed.pinned) + sum(len(d.items) for d in trimmed.digests)
                + len(trimmed.references) + len(trimmed.matches))
    pack = ContextPack(
        scope=ContextScope(project=g.project, niche=g.niche_path, type=g.type_filter),
        pinned=trimmed.pinned,
        digests=trimmed.digests,
        matches=trimmed.matches,
        references=trimmed.references,
        board=g.board,
        board_omitted=g.board_omitted,
        handoffs=g.handoffs,
        handoffs_omitted=g.handoffs_omitted,
        catalog=Catalog(niches=catalog.niches, types=catalog.types, hints=hints),
        meta=ContextMeta(returned=returned, truncated=trimmed.truncated or bool(held),
                         budget_tokens=g.budget_tokens, used_tokens=trimmed.used_tokens,
                         pinned_max_rules=max_rules, pinned_max_chars=max_chars,
                         pinned_global_max_rules=global_max_rules,
                         pinned_global_max_chars=global_max_chars,
                         held_back=len(held), hint=g.hint),
    )
    # What the agent is actually sent: the compact rendering, every section included.
    pack.meta.rendered_tokens = estimate_tokens(render.context(pack))
    return pack


# What a session-start hook may print, its last line break included. Claude Code keeps
# 10,000 characters of a hook's plain output; Codex 2,500 tokens counted as ceil(UTF-8
# bytes / 4). Bytes bound both (a character is at least one byte); the rest is room for
# whatever the user's shell profile prints ahead of the hook. Past either cap the agent
# gets a preview, not rules.
SESSION_MAX_BYTES = 9_000
SESSION_HELD_REASON = "the size limit on a session-start hook's output"
# The global rules' share of what the hook can show, as in the default caps (4,000 of
# 10,000): a raised project cap must not crowd them out, nor they the project's.
SESSION_GLOBAL_SHARE = 0.4
# Held rules are named within these bounds, so naming them never takes the rules' room.
SESSION_HELD_LABEL_BYTES = 1_500
SESSION_HELD_NUMBERS = 60
# The rules' allowance is tried from all the room down, this many characters a step.
_SESSION_STEP = 250
# Session-start coordination caps: bounded independently and shrunk BEFORE rules in force.
SESSION_BOARD_MAX_ITEMS = 5
SESSION_BOARD_MAX_BYTES = 900
SESSION_HANDOFF_MAX_NOTES = 4
SESSION_HANDOFF_MAX_BYTES = 800


def _coordination_summary(g: Gathered) -> str | None:
    """One compact pointer line when full board/handoffs must yield room to rules."""
    board_total = len(g.board) + g.board_omitted
    handoffs_total = len(g.handoffs) + g.handoffs_omitted
    if not board_total and not handoffs_total:
        return None
    parts: list[str] = []
    calls: list[str] = []
    if board_total:
        parts.append(f"{board_total} active on board")
        calls.append("board(project)")
    if handoffs_total:
        noun = "unread handoff note" if handoffs_total == 1 else "unread handoff notes"
        parts.append(f"{handoffs_total} {noun}")
        calls.append("handoff(project)")
    return (f"Coordination: {', '.join(parts)}; call {' / '.join(calls)} "
            "(omitted here to keep room for rules).")


def fit_session(g: Gathered, *, opening: str, max_rules: int, max_chars: int,
                global_max_rules: int, global_max_chars: int) -> tuple[ContextPack, str]:
    """The largest session pack whose rendering, with a final line break, fits
    ``SESSION_MAX_BYTES`` of UTF-8: the configured caps (with compact coordination) when
    they fit; else coordination collapses to a one-line pointer (or omits the pointer if
    that keeps all configured rules in force) BEFORE any rule allowance is reduced; else
    rule allowances step down in absolute characters (global rules keeping their share and
    taking what project rules leave), every held rule named or counted. Every other part
    is bounded, so only an extreme project name can reach ``session_cut``."""
    room = SESSION_MAX_BYTES - 1
    board_total = len(g.board) + g.board_omitted
    handoffs_total = len(g.handoffs) + g.handoffs_omitted
    has_coord = bool(board_total or handoffs_total)
    # 1. Configured rule caps with full session coordination (board + unread handoffs).
    result = assemble(g, max_rules=max_rules, max_chars=max_chars,
                      global_max_rules=global_max_rules, global_max_chars=global_max_chars,
                      held_label_bytes=SESSION_HELD_LABEL_BYTES,
                      held_numbers=SESSION_HELD_NUMBERS)
    text = render.session(result, opening)
    if len(text.encode("utf-8")) <= room:
        return result, text

    # 2. Coordination yields to rules in force: collapse board/handoffs to a ~90-byte
    #    pointer (or drop even the pointer if that keeps full configured rules intact)
    #    before lowering max_chars or global_max_chars by a single character.
    work = g
    if has_coord:
        summary = _coordination_summary(g)
        extra_hints = [*g.count_hints, summary] if summary else list(g.count_hints)
        work = replace(g, board=[], board_omitted=board_total,
                       handoffs=[], handoffs_omitted=handoffs_total,
                       count_hints=extra_hints)
        result = assemble(work, max_rules=max_rules, max_chars=max_chars,
                          global_max_rules=global_max_rules, global_max_chars=global_max_chars,
                          held_label_bytes=SESSION_HELD_LABEL_BYTES,
                          held_numbers=SESSION_HELD_NUMBERS)
        text = render.session(result, opening)
        if len(text.encode("utf-8")) <= room:
            return result, text
        # If the compact pointer itself was the only thing pushing configured rules past
        # room, drop the pointer so zero rules are held back.
        bare = replace(g, board=[], board_omitted=board_total,
                       handoffs=[], handoffs_omitted=handoffs_total)
        bare_result = assemble(bare, max_rules=max_rules, max_chars=max_chars,
                               global_max_rules=global_max_rules, global_max_chars=global_max_chars,
                               held_label_bytes=SESSION_HELD_LABEL_BYTES,
                               held_numbers=SESSION_HELD_NUMBERS)
        bare_text = render.session(bare_result, opening)
        if len(bare_text.encode("utf-8")) <= room:
            return bare_result, bare_text

    # 3. Rules themselves exceed room: step down rule allowances while keeping global share.
    global_need = _need(work.global_pinned[:global_max_rules], min(global_max_chars, room))
    project_need = _need(work.pinned[:max_rules], min(max_chars, room))
    for allowance in range(room, -1, -_SESSION_STEP):
        share = min(global_max_chars, global_need,
                    max(int(allowance * SESSION_GLOBAL_SHARE), allowance - project_need))
        project_chars = min(max_chars, allowance - share)
        global_chars = share
        reasons = {}
        if project_chars < max_chars:
            reasons[budget.CHAR_CAP] = SESSION_HELD_REASON
        if global_chars < global_max_chars:
            reasons[budget.GLOBAL_CHAR_CAP] = SESSION_HELD_REASON
        result = assemble(work, max_rules=max_rules, max_chars=project_chars,
                          global_max_rules=global_max_rules, global_max_chars=global_chars,
                          cap_reasons=reasons, held_label_bytes=SESSION_HELD_LABEL_BYTES,
                          held_numbers=SESSION_HELD_NUMBERS)
        text = render.session(result, opening)
        if len(text.encode("utf-8")) <= room:
            return result, text
    return result, render.session_cut(text, work.project, room)


def _need(rules: list[MemoryItem], ceiling: int) -> int:
    """The characters these rules' lines take, counted no further than ``ceiling``."""
    total = 0
    for item in rules:
        total += budget.rule_chars(item)
        if total > ceiling:
            return ceiling
    return total
