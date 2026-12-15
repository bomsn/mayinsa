"""Explicit search-first sibling to context(): recall() and find_claims().

recall() is for when the agent DOES know what it wants (a pull). find_claims() is
the drift / idea-dedup view: similarity-ranked prior claims, optionally including
superseded ones so the agent can see "we changed our position."
"""

from __future__ import annotations

from ..models import ClaimHit, ContextScope, FindClaimsResult, MemoryItem, RecallResult
from ..store import get_store
from . import hygiene, refs
from .taxonomy import (
    claim_preset,
    require_niche_row,
    require_project_row,
    resolve_scope_niche_ids,
    slugify,
)

_FIND_CLAIMS_THRESHOLD = 0.15


def recall(
    project: str,
    *,
    niche: str | None = None,
    type: str | None = None,
    query: str | None = None,
    limit: int = 10,
) -> RecallResult:
    limit = max(1, min(limit, 50))
    query = hygiene.clean_query(query)
    with get_store().read() as tx:
        proj = require_project_row(tx, project)
        project_id = proj["id"]

        # An unknown niche used to fall through to an UNSCOPED search of the whole
        # project, returning results the caller never asked for. Fail loudly instead.
        if niche:
            require_niche_row(tx, project_id, niche)
        niche_ids = resolve_scope_niche_ids(tx, project_id, niche) if niche else None

        # A named type is looked up even if archived; "all types" means live ones.
        type_ids = (tx.type_ids(project_id, slug=slugify(type), include_archived=True)
                    if type else tx.type_ids(project_id))

        results: list[MemoryItem] = []
        if query and query.strip():
            if type_ids:
                hits = tx.text_search(project_id, niche_ids, type_ids, query, limit + 1)
                rows = tx.hydrate([h.memory_id for h in hits])
                results = [
                    MemoryItem(id=h.memory_id, item=refs.render(rows[h.memory_id]["item_no"]),
                               type=rows[h.memory_id]["type"], text=rows[h.memory_id]["content"],
                               niche=rows[h.memory_id]["niche"], score=round(h.score, 4))
                    for h in hits if h.memory_id in rows
                ]
        else:
            # structured browse: most-recent live rows in scope
            results = [MemoryItem(id=r["id"], item=refs.render(r["item_no"]), type=r["type"],
                                  text=r["content"], niche=r["niche"])
                       for r in tx.recent(project_id, niche_ids, type_ids, limit + 1)]

        more = len(results) > limit
        results = results[:limit]
        return RecallResult(
            scope=ContextScope(project=proj["slug"], niche=niche, type=type),
            query=query,
            results=results,
            returned=len(results),
            limit=limit,
            more=more,
        )


def find_claims(project: str, topic: str, *, include_superseded: bool = True, limit: int = 10) -> FindClaimsResult:
    limit = max(1, min(limit, 50))
    topic = hygiene.clean_query(topic) or ""
    with get_store().read() as tx:
        proj = require_project_row(tx, project)
        project_id = proj["id"]

        # A preset names the types holding what a project published (GTM: the ledger,
        # claims, the blog index); a project holding none of them searches every type.
        preset = claim_preset(tx, project_id)
        type_ids = [tid for slug in (preset.claim_types if preset else ())
                    for tid in tx.type_ids(project_id, slug=slug, include_archived=True)]
        if not type_ids:
            type_ids = tx.type_ids(project_id)

        claims: list[ClaimHit] = []
        for r in tx.claim_candidates(project_id, type_ids, topic,
                                     include_superseded=include_superseded, limit=limit):
            sim = float(r["sim"] or 0.0)
            if sim < _FIND_CLAIMS_THRESHOLD:
                continue
            claims.append(
                ClaimHit(
                    id=r["id"], item=refs.render(r["item_no"]), date=r["date"],
                    platform=r["platform"],
                    claim=r["claim"], number=r["number"], similarity=round(sim, 4),
                    status="active" if r["is_active"] else "superseded",
                )
            )
        return FindClaimsResult(
            project=proj["slug"], topic=topic, claims=claims, returned=len(claims),
            threshold=_FIND_CLAIMS_THRESHOLD, includes_superseded=include_superseded,
        )
