"""Pack assembly: turn what surfacing gathered into the ContextPack the agent reads.

Pure: no store, no I/O. What the pack SAYS (hints, catalog guidance, budget trims)
is decided here once, so every store produces the identical pack from the same rows.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from ..models import (
    Catalog,
    CatalogNiche,
    CatalogType,
    ContextMeta,
    ContextPack,
    ContextScope,
    DigestBlock,
    MemoryItem,
    Section,
)
from . import budget, render, session_text
from .ranking import estimate_tokens


@dataclass
class Gathered:
    project: dict  # its row
    niche_path: str | None
    type_filter: str | None
    hint: str | None
    budget_tokens: int
    is_global: bool
    niche_id: str | None = None  # of the area worked in, once there is one
    areas: list[str] | None = None  # that one, those above it and below it; None: all of them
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
    count_hints: list[str] = field(default_factory=list)  # e.g. how many failed ideas, how to check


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
    # "Never miss" is scope-relative: the rules of an area below aren't in this pack.
    # Advertise where they exist so the agent asks for them instead of missing them.
    if g.child_pins:
        summary = render.bounded_join([f"{r['slug']}({r['pins']})" for r in g.child_pins], ", ")
        hints.append(
            f"Areas with rules of their own, not loaded here: {summary}. "
            f"Pass area=<path> to load them before acting in that area."
        )
    elif niches:
        hints.append("context(project, area=<path>) gives everything an area holds.")
    return Catalog(niches=niches, types=types, hints=hints)


# Proposals don't apply, so the pack only points at them: the first few, then a count.
PROPOSALS_NAMED = 20


def _waiting_hints(g: Gathered) -> list[str]:
    """What waits here: suggested rules and ideas, each with the call that lists them."""
    hints = []
    if g.proposed:
        waiting = ", ".join(g.proposed[:PROPOSALS_NAMED])
        more = len(g.proposed) - PROPOSALS_NAMED
        if more > 0:
            waiting += (f" and {more} more (list(project, kind='rule', status='suggested') "
                        "shows them all)")
        hints.append(
            f"{len(g.proposed)} suggested rule(s) await the user's confirmation and are not "
            f"in force: {waiting}. Ask the user; on their yes, "
            f'update(item, project="{g.project["slug"]}", status="active", origin="user") puts it '
            "in force."
        )
    if g.open_items:
        stale = f", {g.stale_items} stale" if g.stale_items else ""
        hints.append(f"Backlog: {g.open_items} open item(s){stale}; "
                     "list(project, kind='item') shows them all.")
    return hints


def assemble(g: Gathered, *, max_rules: int, max_chars: int, global_max_rules: int = 15,
             global_max_chars: int = 4000,
             titles: budget.TitleRoom = budget.TitleRoom()) -> ContextPack:
    """The pack as an agent gets it: the most important rules in full, every other rule in
    force by its title, then what the token budget has room for."""
    catalog = _catalog(g)
    trimmed = budget.apply(pinned=g.pinned, digests=g.digests, references=g.references,
                           matches=g.matches, budget=g.budget_tokens, hint=g.hint,
                           max_rules=max_rules, max_chars=max_chars,
                           global_pinned=g.global_pinned, global_max_rules=global_max_rules,
                           global_max_chars=global_max_chars)

    hints = ([g.missing_niche] if g.missing_niche else []) + list(catalog.hints)
    named = budget.name_held(trimmed.held, trimmed.global_held, titles)
    held = len(trimmed.held) + len(trimmed.global_held)
    hints += _waiting_hints(g)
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
                     "tokens); pass a larger budget, a type, or an area to see more.")

    returned = (len(trimmed.pinned) + sum(len(d.items) for d in trimmed.digests)
                + len(trimmed.references) + len(trimmed.matches))
    pack = ContextPack(
        scope=ContextScope(project=g.project["slug"], niche=g.niche_path, type=g.type_filter),
        pinned=trimmed.pinned,
        titles=named.titles,
        digests=trimmed.digests,
        matches=trimmed.matches,
        references=trimmed.references,
        catalog=Catalog(niches=catalog.niches, types=catalog.types, hints=hints),
        meta=ContextMeta(returned=returned,
                         truncated=trimmed.truncated or bool(named.unnamed + named.unnamed_global),
                         budget_tokens=g.budget_tokens, used_tokens=trimmed.used_tokens,
                         pinned_max_rules=max_rules, pinned_max_chars=max_chars,
                         pinned_global_max_rules=global_max_rules,
                         pinned_global_max_chars=global_max_chars,
                         held_back=held, unnamed=named.unnamed,
                         unnamed_global=named.unnamed_global, hint=g.hint),
    )
    return add(pack, [])


def add(pack: ContextPack, sections: list[Section]) -> ContextPack:
    """The pack with an extension's sections in it. ``rendered_tokens`` is what the agent is
    actually sent: the compact rendering, every section included."""
    pack.sections += [s for s in sections if s.lines or s.hint]
    pack.meta.rendered_tokens = estimate_tokens(render.context(pack))
    return pack


# What a session-start hook may print, its last line break included. Claude Code keeps
# 10,000 characters of a hook's plain output; Codex 2,500 tokens counted as ceil(UTF-8
# bytes / 4). Bytes bound both (a character is at least one byte); the rest is room for
# whatever the user's shell profile prints ahead of the hook. Past either cap the agent
# gets a preview, not rules.
SESSION_MAX_BYTES = 9_000
# The global rules' share of what the hook can show, as in the default caps (4,000 of
# 10,000): a raised project cap must not crowd them out, nor they the project's.
SESSION_GLOBAL_SHARE = 0.4
# Rules without room in full are named within these bounds, so naming them never takes the
# room of the ones shown.
SESSION_TITLES = budget.TitleRoom(each=40, total=1_900,
                                  measure=lambda line: len(line.encode("utf-8")))
# The rules' allowance is tried from all the room down, this many characters a step.
_SESSION_STEP = 250


def fit_session(g: Gathered, *, opening: str, max_rules: int, max_chars: int,
                global_max_rules: int, global_max_chars: int) -> tuple[ContextPack, str]:
    """The largest session pack whose rendering, with a final line break, fits
    ``SESSION_MAX_BYTES`` of UTF-8: the configured caps when they fit; else the rules'
    allowance steps down in absolute characters (global rules keeping their share and
    taking what project rules leave), every other rule named by title or counted. Every
    other part is bounded, so only an extreme project name can reach ``session_cut``."""
    room = SESSION_MAX_BYTES - 1

    def attempt(own: int, glob: int,
                titles: budget.TitleRoom = SESSION_TITLES) -> tuple[ContextPack, str, int]:
        result = assemble(g, max_rules=max_rules, max_chars=own,
                          global_max_rules=global_max_rules, global_max_chars=glob,
                          titles=titles)
        text = session_text.session(result, opening)
        return result, text, room - len(text.encode("utf-8"))

    def fitted(own: int, glob: int) -> tuple[ContextPack, str] | None:
        """This allowance if it fits, with the bytes it leaves given to more titles."""
        result, text, left = attempt(own, glob)
        if left < 0:
            return None
        if result.meta.unnamed or result.meta.unnamed_global:
            wider = replace(SESSION_TITLES, total=SESSION_TITLES.total + left)
            fuller, more, over = attempt(own, glob, wider)
            if over >= 0:
                return fuller, more
        return result, text

    if done := fitted(max_chars, global_max_chars):
        return done
    global_need = _need(g.global_pinned[:global_max_rules], min(global_max_chars, room))
    project_need = _need(g.pinned[:max_rules], min(max_chars, room))
    for allowance in range(room, -1, -_SESSION_STEP):
        share = min(global_max_chars, global_need,
                    max(int(allowance * SESSION_GLOBAL_SHARE), allowance - project_need))
        if done := fitted(min(max_chars, allowance - share), share):
            return done
    result, text, _ = attempt(0, 0)
    return result, session_text.session_cut(text, g.project["slug"], room)


def _need(rules: list[MemoryItem], ceiling: int) -> int:
    """The characters these rules' lines take, counted no further than ``ceiling``."""
    total = 0
    for item in rules:
        total += budget.rule_chars(item)
        if total > ceiling:
            return ceiling
    return total
