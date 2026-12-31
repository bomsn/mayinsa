"""The push engine: context() assembles a compact pack from a weak hint.

This is the product. The agent declares where it is (project, optionally a niche
and a hint); the taxonomy + per-type surfacing policy decide what reaches it —
no search required for the guaranteed parts (pinned + digest), and a catalog that
advertises what else exists so the agent can drill down without knowing to ask.

This module decides what to fetch for a scope; ``pack.py`` decides what the pack says.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from .. import extensions, presets
from ..config import get_settings
from ..models import ContextPack, DigestBlock, MemoryItem
from ..names import APP
from ..store import ReadTx, ScoredId, get_store
from . import budget, faults, handed_out, hygiene, in_force, kinds, pack, refs
from .refs import GLOBAL_SLUG
from .errors import InvalidInput, NotFound
from .in_force import memory_item
from .areas import (
    callers_own,
    niche_children,
    path_now,
    require_niche_row,
    resolve_scope_niche_ids,
)
from .slugs import PROJECT_WIDE, ancestor_paths, slugify
from .taxonomy import claim_preset, require_project_row

logger = logging.getLogger(APP)

_REFERENCES_LIMIT = 20
_MAX_BUDGET = 1_000_000
_CHILD_PINS_LIMIT = 10


def _hydrate(tx: ReadTx, hits: list[ScoredId], *, force_niche: str | None = None,
             project: str | None = None) -> list[MemoryItem]:
    """Turn ranked hits into MemoryItems, preserving hit order."""
    rows = tx.hydrate([h.memory_id for h in hits])
    return [memory_item(rows[h.memory_id], niche=force_niche, project=project,
                        score=round(h.score, 4))
            for h in hits if h.memory_id in rows]


def context(
    project: str,
    *,
    niche: str | None = None,
    type: str | None = None,
    hint: str | None = None,
    budget_tokens: int | None = None,
) -> ContextPack:
    """What an app starts a task with. Counts as a visit: what it showed is noted."""
    g, result = _look(project, niche=niche, type=type, hint=hint, budget_tokens=budget_tokens)
    _stamp(g, result)
    return result


def preview(
    project: str,
    *,
    niche: str | None = None,
    type: str | None = None,
    hint: str | None = None,
    budget_tokens: int | None = None,
) -> ContextPack:
    """The very pack a visit would get, without the visit."""
    return _look(project, niche=niche, type=type, hint=hint, budget_tokens=budget_tokens)[1]


def _look(project: str, *, niche: str | None, type: str | None, hint: str | None,
          budget_tokens: int | None) -> tuple[pack.Gathered, ContextPack]:
    settings = get_settings()
    # `budget=0` is an explicit request for rules only (no records or matches), not "unset".
    budget_tokens = settings.context_token_budget if budget_tokens is None else budget_tokens
    if not 0 <= budget_tokens <= _MAX_BUDGET:
        raise InvalidInput(f"budget must be 0..{_MAX_BUDGET} tokens, got {budget_tokens}")
    with get_store().read() as tx:
        g = _gather(tx, project, niche=niche, type=type, hint=hint,
                    budget_tokens=budget_tokens)
        for each in extensions.installed():
            g.pinned = each.rules_first(g.pinned, hint or "")
            g.global_pinned = each.rules_first(g.global_pinned, hint or "")
        result = pack.assemble(g, **in_force.caps(settings),
                               titles=budget.TitleRoom(total=settings.pinned_titles_max_chars))
        if g.project["archived_at"] is None:
            pack.add(result, [s for each in extensions.installed()
                              for s in each.pack_sections(tx, g.project, g.areas, result)])
    return g, result


def session(project: str, opening: str, *, qualified: bool = False,
            niche: str | None = None) -> tuple[ContextPack, str]:
    """What a session-start hook pushes: the project-wide rules in force (plus the
    pinned area's rules when ``niche`` or the caller's ``default_niche`` is set) and
    the pointers to everything else, fitted to what a client keeps of a hook's output
    (``pack.fit_session``). Records, references and matches depend on the area and the
    task, so the agent pulls them with context(); they aren't read here. ``qualified``
    names every item with its project (``global#3``): for a session bound to no project,
    where a bare ``#3`` would name nothing."""
    settings = get_settings()
    # One snapshot: the pack is read at every session start, and an import or a hard
    # delete committing between two of its statements must not tear it.
    with get_store().snapshot() as tx:
        g = _gather(tx, project, niche=niche, budget_tokens=0, records=False,
                    qualified=qualified)
    result, text = pack.fit_session(g, opening=opening, **in_force.caps(settings))
    _stamp(g, result)
    return result, text


def _gather(tx: ReadTx, project: str, *, niche: str | None = None, type: str | None = None,
            hint: str | None = None, budget_tokens: int, records: bool = True,
            qualified: bool = False) -> pack.Gathered:
    """Everything a pack for this scope can show. ``records=False`` leaves out the
    budgeted sections (references, recent records, matches); ``qualified`` names this
    project's rules and proposals with the project (``acme#3``)."""
    settings = get_settings()
    type_filter = slugify(type) if type else None
    proj = require_project_row(tx, project)
    project_id = proj["id"]
    niche = hygiene.given(niche)
    from_default = False
    if niche is not None and niche.strip() == PROJECT_WIDE:
        niche_path = None
    elif niche is not None:
        niche_path = path_now(tx, project_id, niche)
    else:
        niche_path = callers_own(tx, proj)
        from_default = niche_path is not None
    # Scope = the niche path + its existing ancestors, plus project-wide rows.
    niche_ids = resolve_scope_niche_ids(tx, project_id, niche_path) if niche_path else []

    g = pack.Gathered(project=proj, niche_path=niche_path, type_filter=type_filter,
                      hint=hint, budget_tokens=budget_tokens,
                      is_global=proj["slug"] == GLOBAL_SLUG,
                      niche_id=_area_id(tx, project_id, niche_path),
                      areas=_area_ids(tx, project_id, niche_path, niche_ids))

    # Loading context for an area that doesn't exist yet is legitimate (a new
    # activity), so it isn't an error -- but an explicitly requested niche that doesn't
    # exist warns about typos (a pinned default area auto-creates on first write).
    if niche_path and not from_default:
        try:
            require_niche_row(tx, project_id, niche_path)
        except NotFound as e:
            parents = [p for p in ancestor_paths(niche_path) if tx.niche(project_id, p)]
            fallback = (f"its nearest existing parent {parents[-1]!r} plus project-wide memories"
                        if parents else "project-wide memories only")
            g.missing_niche = f"{e}. This pack shows {fallback}."

    named = proj["slug"] if qualified else None
    g.pinned, g.global_pinned = in_force.rules(tx, proj, niche_ids, type_filter, named=named)
    glob = None if g.is_global else tx.project(GLOBAL_SLUG)
    g.proposed = [refs.render(n, named)
                  for n in tx.proposed_rules(project_id, niche_ids, type_filter)]
    if glob and not type_filter:  # as with pinned: a type filter keeps global out
        g.proposed += [refs.render(n, GLOBAL_SLUG)
                       for n in tx.proposed_rules(glob["id"], [], None)]
    counts = tx.item_counts(project_id, list(kinds.OPEN_ITEM_STATUSES),
                            list(kinds.STALE_ITEM_STATUSES),
                            tx.now() - timedelta(days=kinds.STALE_AFTER_DAYS))
    g.open_items, g.stale_items = counts["open"], counts["stale"]

    if records:
        g.references = [memory_item(r) for r in
                        tx.references(project_id, niche_ids, type_filter, _REFERENCES_LIMIT)]

        digest_types = tx.digest_types(project_id, type_filter)
        batched = tx.digests(project_id, [(dt["id"], dt["digest_n"]) for dt in digest_types],
                             niche_ids)
        for dt in digest_types:
            rows, total = batched.get(dt["id"], ([], 0))
            if rows:
                items = [memory_item(r, type=dt["slug"]) for r in rows]
                g.digests.append(DigestBlock(type=dt["slug"], n=len(items), total=total,
                                             items=items))

        hint = hygiene.clean_query(hint)
        if hint and hint.strip():
            onq = tx.type_ids(project_id, policy="on_query", slug=type_filter)
            if onq:
                g.matches += _hydrate(tx, tx.text_search(
                    project_id, niche_ids if niche_path else None, onq, hint,
                    settings.onquery_topk))
            # Global patterns/notes relevant to the hint also surface (cross-project).
            if glob and not type_filter:
                g_onq = tx.type_ids(glob["id"], policy="on_query")
                if g_onq:
                    g.matches += _hydrate(tx, tx.text_search(
                        glob["id"], None, g_onq, hint, settings.onquery_topk),
                        force_niche="global", project=GLOBAL_SLUG)

    g.child_niches = niche_children(tx, project_id, niche_path)
    g.types = tx.types_with_counts(project_id)
    preset = claim_preset(tx, project_id)
    if preset and preset.drift_hint and {r["slug"] for r in g.types} & set(preset.claim_types):
        g.drift_hint = preset.drift_hint  # only while a claim type is live
    g.count_hints = presets.count_hints({r["slug"]: int(r["count"]) for r in g.types})
    g.child_pins = tx.child_niche_pins(project_id, niche_path, _CHILD_PINS_LIMIT)
    return g


def _area_ids(tx: ReadTx, project_id: str, path: str | None,
              above: list[str]) -> list[str] | None:
    """The areas whose work concerns somebody at ``path``: it, ``above`` it and below it. None
    for the whole project."""
    return sorted({*above, *tx.niche_subtree_ids(project_id, path)}) if path else None


def _area_id(tx: ReadTx, project_id: str, path: str | None) -> str | None:
    """None too for an area nobody has saved anything in yet."""
    area = tx.niche(project_id, path) if path else None
    return area["id"] if area else None


def _stamp(g: pack.Gathered, result: ContextPack) -> None:
    """Record what a pack showed: when each item was last seen, and which app had it."""
    shown = [i.id for i in result.pinned + result.matches + result.references]
    shown += [i.id for d in result.digests for i in d.items]
    try:
        get_store().mark_surfaced(shown)
    except Exception as e:  # noqa: BLE001 - bookkeeping must never fail the pack
        faults.report(faults.Fault.SHOWN, e)  # a read-only role, a replica
    handed_out.pack(g.project["id"], g.niche_id, result)
