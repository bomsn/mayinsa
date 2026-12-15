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

from .. import identity, presets
from ..config import get_settings
from ..models import ContextPack, DigestBlock, MemoryItem
from ..names import APP
from ..store import ReadTx, ScoredId, get_store
from . import board, hygiene, kinds, notes, pack, refs, render
from .refs import GLOBAL_SLUG
from .errors import InvalidInput, NotFound
from .taxonomy import (
    PROJECT_WIDE,
    ancestor_paths,
    caller_default_niche,
    niche_children,
    claim_preset,
    require_niche_row,
    require_project_row,
    resolve_scope_niche_ids,
    slugify,
    slugify_path,
)

logger = logging.getLogger(APP)
_stamp_failed_logged = False

_REFERENCES_LIMIT = 20
_MAX_BUDGET = 1_000_000
_CHILD_PINS_LIMIT = 10

# Who put a rule in force decides which rules a capped pack keeps first: what the user
# said (verified, then stated) before what was imported or set by the system.
_ORIGIN_RANK = {"user_verified": 0, "user": 1, "import": 2, "system": 3}


def _pin_order(r: dict, depth: int) -> tuple:
    """Most important first: who put the rule in force, then the most specific scope (a
    rule for this niche before a project-wide one, a project rule before a global one),
    then the type's priority, salience and recency; the item number makes it total.

    Scope ranks above priority because priorities are per-project scales: a global type's
    100 says nothing against a project type's 95. On live data the reverse let ten global
    house-style preferences fill most of a Reddit pack's cap ahead of its own rules.
    A rule the user stated still outranks imported ones in any scope."""
    return (_ORIGIN_RANK.get(r["origin"], len(_ORIGIN_RANK)), -depth, -r["priority"],
            -r["salience"], -r["valid_from"].timestamp(), r["item_no"])


def _item(r: dict, *, niche: str | None = None, type: str | None = None,
          project: str | None = None, score: float | None = None) -> MemoryItem:
    """``project`` qualifies the item reference of a row shown outside its own project."""
    return MemoryItem(id=r["id"], item=refs.render(r["item_no"], project),
                      type=type or r["type"], text=r["content"], niche=niche or r.get("niche"),
                      score=score, origin=r["origin"], saved_at=r["saved_at"],
                      client=r["client"], agent=r.get("agent"), body_chars=r["body_chars"])


def _hydrate(tx: ReadTx, hits: list[ScoredId], *, force_niche: str | None = None,
             project: str | None = None) -> list[MemoryItem]:
    """Turn ranked hits into MemoryItems, preserving hit order."""
    rows = tx.hydrate([h.memory_id for h in hits])
    return [_item(rows[h.memory_id], niche=force_niche, project=project,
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
    settings = get_settings()
    # `budget=0` is an explicit request for rules only (no records or matches), not "unset".
    budget_tokens = settings.context_token_budget if budget_tokens is None else budget_tokens
    if not 0 <= budget_tokens <= _MAX_BUDGET:
        raise InvalidInput(f"budget must be 0..{_MAX_BUDGET} tokens, got {budget_tokens}")
    with get_store().read() as tx:
        g = _gather(tx, project, niche=niche, type=type, hint=hint,
                    budget_tokens=budget_tokens)
    result = pack.assemble(g, max_rules=settings.pinned_max_rules,
                           max_chars=settings.pinned_max_chars,
                           global_max_rules=settings.pinned_global_max_rules,
                           global_max_chars=settings.pinned_global_max_chars)
    _stamp(result)
    board.renew_caller_leases()
    return result


def session(project: str, opening: str, *, qualified: bool = False,
            niche: str | None = None) -> tuple[ContextPack, str]:
    """What a session-start hook pushes: the project-wide rules in force (plus the
    pinned department's rules when ``niche`` or the caller's ``default_niche`` is set),
    compact active board items and unread handoff notes (shrinking before rules in force),
    and the pointers to everything else, fitted to what a client keeps of a hook's output
    (``pack.fit_session``). Strictly read-only on leases and handoffs (never renews leases,
    never acks notes). Records, references and matches depend on the area and the task, so
    the agent pulls them with context(); they aren't read here. ``qualified`` names every
    item with its project (``global#3``): for a session bound to no project, where a bare
    ``#3`` would name nothing."""
    settings = get_settings()
    # One snapshot: the pack is read at every session start, and an import or a hard
    # delete committing between two of its statements must not tear it.
    with get_store().snapshot() as tx:
        g = _gather(tx, project, niche=niche, budget_tokens=0, records=False,
                    qualified=qualified)
    result, text = pack.fit_session(g, opening=opening, max_rules=settings.pinned_max_rules,
                                    max_chars=settings.pinned_max_chars,
                                    global_max_rules=settings.pinned_global_max_rules,
                                    global_max_chars=settings.pinned_global_max_chars)
    _stamp(result)
    return result, text


def coordination_check(project: str, *, niche: str | None = None,
                       all_board: bool = False, server: str | None = None) -> str:
    """Strictly read-only coordination snapshot for optional mid-session hooks
    (``UserPromptSubmit`` / ``PostToolUse``): stale board leases (or all active board items
    with ``all_board=True``) and unread handoff notes in scope. Returns ``""`` when there
    is nothing to report. Never renews leases, never acks notes, never stamps."""
    with get_store().snapshot() as tx:
        proj = require_project_row(tx, project)
        if proj["slug"] == GLOBAL_SLUG or proj.get("archived_at") is not None:
            return ""
        project_id = proj["id"]
        niche_given = hygiene.given(niche)
        if niche_given is not None and niche_given.strip() == PROJECT_WIDE:
            niche_path = None
        elif niche_given is not None:
            niche_path = slugify_path(niche_given)
        else:
            niche_path = caller_default_niche(proj["slug"])
        niche_ids = resolve_scope_niche_ids(tx, project_id, niche_path) if niche_path else []
        board_niche_ids = (
            sorted(set(niche_ids) | set(tx.niche_subtree_ids(project_id, niche_path)))
            if niche_path else None
        )
        now = tx.now()
        caller_agent = identity.current().agent if identity.current() else None
        board_items, board_omitted = board.pack_items(
            tx, project_id, proj["slug"], board_niche_ids, now,
            caller_agent=caller_agent,
            max_items=pack.SESSION_BOARD_MAX_ITEMS,
            max_bytes=pack.SESSION_BOARD_MAX_BYTES,
            stale_only=not all_board,
        )
        handoffs, handoffs_omitted = notes.pack_notes(
            tx, project_id, proj["slug"], board_niche_ids, now,
            caller_agent=caller_agent,
            max_notes=pack.SESSION_HANDOFF_MAX_NOTES,
            max_bytes=pack.SESSION_HANDOFF_MAX_BYTES,
            exclude_self_broadcasts=True,
        )
    return render.coordination_check(
        proj["slug"], board_items, board_omitted, handoffs, handoffs_omitted,
        server=server, agent=caller_agent, niche=niche_path,
    )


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
        niche_path = slugify_path(niche)
    else:
        default = caller_default_niche(proj["slug"])
        if default is not None:
            niche_path = default
            from_default = True
        else:
            niche_path = None
    # Scope = the niche path + its existing ancestors, plus project-wide rows.
    niche_ids = resolve_scope_niche_ids(tx, project_id, niche_path) if niche_path else []

    g = pack.Gathered(project=proj["slug"], niche_path=niche_path, type_filter=type_filter,
                      hint=hint, budget_tokens=budget_tokens,
                      is_global=proj["slug"] == GLOBAL_SLUG)

    # Loading context for an area that doesn't exist yet is legitimate (a new
    # activity), so it isn't an error -- but an explicitly requested niche that doesn't
    # exist warns about typos (a pinned default department auto-creates on first write).
    if niche_path and not from_default:
        try:
            require_niche_row(tx, project_id, niche_path)
        except NotFound as e:
            parents = [p for p in ancestor_paths(niche_path) if tx.niche(project_id, p)]
            fallback = (f"its nearest existing parent {parents[-1]!r} plus project-wide memories"
                        if parents else "project-wide memories only")
            g.missing_niche = f"{e}. This pack shows {fallback}."

    named = proj["slug"] if qualified else None
    ranked = [(_pin_order(r, r["niche"].count("/") + 1 if r["niche"] else 0),
               _item(r, project=named))
              for r in tx.pinned(project_id, niche_ids, type_filter)]
    g.pinned = [item for _, item in sorted(ranked, key=lambda ri: ri[0])]
    # Global rules (the user's cross-project preferences) come with every project's
    # rules, capped on their own so neither layer crowds out the other. Skipped when
    # a type filter narrows the pack.
    glob = None if g.is_global else tx.project(GLOBAL_SLUG)
    if glob and not type_filter:
        ranked_global = [(_pin_order(r, -1), _item(r, niche="global", project=GLOBAL_SLUG))
                         for r in tx.global_pinned(GLOBAL_SLUG)]
        g.global_pinned = [item for _, item in sorted(ranked_global, key=lambda ri: ri[0])]

    g.proposed = [refs.render(n, named)
                  for n in tx.proposed_rules(project_id, niche_ids, type_filter)]
    if glob and not type_filter:  # as with pinned: a type filter keeps global out
        g.proposed += [refs.render(n, GLOBAL_SLUG)
                       for n in tx.proposed_rules(glob["id"], [], None)]
    now = tx.now()
    counts = tx.item_counts(project_id, list(kinds.OPEN_ITEM_STATUSES),
                            list(kinds.STALE_ITEM_STATUSES),
                            now - timedelta(days=kinds.STALE_AFTER_DAYS))
    g.open_items, g.stale_items = counts["open"], counts["stale"]

    if (records or not g.is_global) and proj.get("archived_at") is None:
        board_niche_ids = (
            sorted(set(niche_ids) | set(tx.niche_subtree_ids(project_id, niche_path)))
            if niche_path else None
        )
        caller_agent = identity.current().agent if identity.current() else None
        if records:
            g.board, g.board_omitted = board.pack_items(
                tx, project_id, proj["slug"], board_niche_ids, now,
                caller_agent=caller_agent,
            )
            g.handoffs, g.handoffs_omitted = notes.pack_notes(
                tx, project_id, proj["slug"], board_niche_ids, now,
                caller_agent=caller_agent,
            )
        else:
            g.board, g.board_omitted = board.pack_items(
                tx, project_id, proj["slug"], board_niche_ids, now,
                caller_agent=caller_agent,
                max_items=pack.SESSION_BOARD_MAX_ITEMS,
                max_bytes=pack.SESSION_BOARD_MAX_BYTES,
            )
            g.handoffs, g.handoffs_omitted = notes.pack_notes(
                tx, project_id, proj["slug"], board_niche_ids, now,
                caller_agent=caller_agent,
                max_notes=pack.SESSION_HANDOFF_MAX_NOTES,
                max_bytes=pack.SESSION_HANDOFF_MAX_BYTES,
            )

    if records:
        g.references = [_item(r) for r in
                        tx.references(project_id, niche_ids, type_filter, _REFERENCES_LIMIT)]

        digest_types = tx.digest_types(project_id, type_filter)
        if digest_types:
            batched = tx.digests([(dt["id"], dt["digest_n"]) for dt in digest_types], niche_ids)
            for dt in digest_types:
                rows, total = batched.get(dt["id"], ([], 0))
                if rows:
                    items = [_item(r, type=dt["slug"]) for r in rows]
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


def _stamp(result: ContextPack) -> None:
    """Record what a pack showed (bookkeeping: staleness reports read it)."""
    shown = [i.id for i in result.pinned + result.matches + result.references]
    shown += [i.id for d in result.digests for i in d.items]
    try:
        get_store().mark_surfaced(shown)
    except Exception:  # noqa: BLE001 - bookkeeping must never fail the pack
        global _stamp_failed_logged
        if not _stamp_failed_logged:  # loud once (a read-only role, a replica), then quiet
            _stamp_failed_logged = True
            logger.warning("could not stamp last_surfaced_at; packs are unaffected",
                           exc_info=True)
