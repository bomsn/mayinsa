"""The rules in force for one place: which apply, in what order, and how much of a pack's
room they take. A pack and the figures a person is shown both start here, so they can't
disagree about what an agent gets."""

from __future__ import annotations

from ..config import Settings, get_settings
from ..models import MemoryItem, RuleRoom
from ..store import ReadTx, Row, get_store
from . import areas, budget, refs, taxonomy

# Who put a rule in force decides which rules a capped pack keeps first: what the user
# said (verified, then stated) before what was imported or set by the system.
_ORIGIN_RANK = {"user_verified": 0, "user": 1, "import": 2, "system": 3}


def _pin_order(r: Row, depth: int) -> tuple:
    """Most important first: who put the rule in force, then the most specific scope (a
    rule for this niche before a project-wide one, a project rule before a global one),
    then the type's priority, salience and recency; the item number makes it total.

    Scope ranks above priority because priorities are per-project scales: a global type's
    100 says nothing against a project type's 95. The reverse would let a few global preferences
    fill the room of a project's own rules.
    A rule the user stated still outranks imported ones in any scope."""
    return (_ORIGIN_RANK.get(r["origin"], len(_ORIGIN_RANK)), -depth, -r["priority"],
            -r["salience"], -r["valid_from"].timestamp(), r["item_no"])


def memory_item(r: Row, *, niche: str | None = None, type: str | None = None,
          project: str | None = None, score: float | None = None) -> MemoryItem:
    """``project`` qualifies the item reference of a row shown outside its own project."""
    return MemoryItem(id=r["id"], item=refs.render(r["item_no"], project),
                      type=type or r["type"], text=r["content"], title=r.get("title"),
                      niche=niche or r.get("niche"),
                      score=score, origin=r["origin"], saved_at=r["saved_at"],
                      client=r["client"], agent=r.get("agent"), body_chars=r["body_chars"])


def rules(tx: ReadTx, project: Row, niche_ids: list[str], type_filter: str | None = None, *,
          named: str | None = None) -> tuple[list[MemoryItem], list[MemoryItem]]:
    """The project's rules for these areas, then the global ones (the user's cross-project
    preferences), each most important first. The two are capped apart, so neither layer
    crowds out the other; a type filter leaves the global ones out. ``named`` qualifies this
    project's own (``acme#3``)."""
    ranked = [(_pin_order(r, r["niche"].count("/") + 1 if r["niche"] else 0),
               memory_item(r, project=named))
              for r in tx.pinned(project["id"], niche_ids, type_filter)]
    shared = []
    if project["slug"] != refs.GLOBAL_SLUG and not type_filter:
        shared = [(_pin_order(r, -1), memory_item(r, niche="global", project=refs.GLOBAL_SLUG))
                  for r in tx.global_pinned(refs.GLOBAL_SLUG)]
    own, glob = ([item for _, item in sorted(layer, key=lambda ri: ri[0])]
                 for layer in (ranked, shared))
    return own, glob


def caps(settings: Settings) -> dict[str, int]:
    """The room a pack gives rules in full, by the names ``pack.assemble`` takes."""
    return {"max_rules": settings.pinned_max_rules, "max_chars": settings.pinned_max_chars,
            "global_max_rules": settings.pinned_global_max_rules,
            "global_max_chars": settings.pinned_global_max_chars}


def room(project: str, niche: str | None = None) -> RuleRoom:
    """How an agent working here gets its rules: how many apply, how many it reads in full,
    how many by title, how many are only counted, and how full the room for whole rules is."""
    settings = get_settings()
    limits = caps(settings)
    with get_store().snapshot() as tx:
        proj = taxonomy.require_project_row(tx, project)
        path = areas.require_niche_row(tx, proj["id"], niche)["slug"] if niche else None
        niche_ids = areas.resolve_scope_niche_ids(tx, proj["id"], path) if path else []
        own, glob = rules(tx, proj, niche_ids)
    cut = budget.apply(pinned=own, digests=[], references=[], matches=[], budget=0,
                       global_pinned=glob, **limits)
    named = budget.name_held(cut.held, cut.global_held,
                             budget.TitleRoom(total=settings.pinned_titles_max_chars))
    wanted = sum(map(budget.rule_chars, own))
    share = max(wanted / max(limits["max_chars"], 1), len(own) / max(limits["max_rules"], 1))
    return RuleRoom(applies=len(own) + len(glob), shared=len(glob), in_full=len(cut.pinned),
                    by_title=len(named.titles), unnamed=named.unnamed + named.unnamed_global,
                    full=min(100, round(share * 100)))
