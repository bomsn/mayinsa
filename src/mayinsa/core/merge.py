"""The write-merge decision: given a prepared write, is it a duplicate, a new version of
something live, or new? Deterministic, no LLM, the same on every store.

Decision order (mem0's ADD/UPDATE/NOOP vocabulary with a deterministic judge):
  1. exact dedup key live in scope          -> Dedup (NOOP, salience bump)
  2. external_id already live               -> Supersede (idempotent upsert)
  3. canonical type + same subject key live -> Supersede (bi-temporal)
  4. log type + trigram near-duplicate      -> Dedup — UNLESS the type declares
                                               dedup_keys, in which case the exact keyed
                                               hash governs and trigram is skipped
  5. otherwise                              -> Add
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from typing import Protocol

from .trigram import similarity

# How many of the most similar rows a backend hands over for exact re-scoring. Only
# the best one can win, so a small window keeps a write cheap on a large bucket.
NEAR_DUP_CANDIDATES = 20


@dataclass(frozen=True)
class Dedup:
    id: str


@dataclass(frozen=True)
class Supersede:
    old_id: str


@dataclass(frozen=True)
class Add:
    pass


Action = Dedup | Supersede | Add


class Lookups(Protocol):
    def live_id_by_hash(self, dedup_hash: bytes, *, exclude_id: str | None = None) -> str | None: ...
    def live_id_by_external_id(self, project_id: str, type_id: str, external_id: str) -> str | None: ...
    def live_id_by_subject(self, type_id: str, subject: str, *,
                           exclude_id: str | None = None) -> str | None: ...
    def near_dup_candidates(self, project_id: str, type_id: str, niche_id: str | None,
                            content: str, limit: int) -> list[dict]: ...


@dataclass(frozen=True)
class Write:
    project_id: str
    type_id: str
    merge_mode: str
    niche_id: str | None
    content: str
    subject: str | None
    dedup_hash: bytes
    is_keyed: bool
    external_id: str | None
    # a partial structured key: near-duplicates must share these metadata values
    scope: dict[str, str] | None = None


# A figure with its sign or comparison: "+12%" and "-12%", "> 40" and "< 40" differ.
_NUMBER = re.compile(r"(?:[+\-−<>≤≥~]\s?)?\d+(?:[.,]\d+)*")
_THOUSANDS = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")


def _figure(token: str) -> str:
    """One way to write a number: '1,000' is '1000', '3.0' is '3', '−5' is '-5'; a sign
    or comparison stays part of it."""
    token = _THOUSANDS.sub("", token.replace("−", "-").replace(" ", "")).replace(",", ".")
    if "." in token:
        token = token.rstrip("0").rstrip(".")
    return token


def same_figures(a: str, b: str) -> bool:
    """Whether two texts state the same numbers. A rewording keeps its figures; a text
    that changes one ("38% of citations" -> "41% of citations", "+12%" -> "-12%") states
    a different fact, however similar the words, and must never be swallowed as a
    duplicate of the old one (that is the drift a claims check exists to show)."""
    return (Counter(_figure(t) for t in _NUMBER.findall(a))
            == Counter(_figure(t) for t in _NUMBER.findall(b)))


def best_near_dup(candidates: list[dict], content: str, threshold: float) -> tuple[str, float] | None:
    """The most similar candidate at or above ``threshold`` that states the same figures;
    the earliest wins a tie."""
    best: tuple[str, float] | None = None
    for c in candidates:
        score = similarity(c["content"], content)
        if (score >= threshold and same_figures(c["content"], content)
                and (best is None or score > best[1])):
            best = (c["id"], score)
    return best


def similar_items(candidates: list[dict], content: str, *, floor: float, ceiling: float,
                  exclude_item: int | None = None, niche_id: str | None = None,
                  limit: int = 5) -> list[tuple[dict, float]]:
    """Existing items that restate ``content`` in other words: score in [floor, ceiling),
    or above the ceiling when the write was kept as its own entry anyway (its figures
    differ, or the near-copy lives in another niche, where dedup doesn't look): the agent
    should see it. Best version per item, most similar first (ties: lowest item number).
    The calling agent decides whether to merge; the server only points."""
    best: dict[int, tuple[dict, float]] = {}
    for c in candidates:
        if c["item_no"] == exclude_item:
            continue
        score = similarity(c["content"], content)
        in_band = (score < ceiling or not same_figures(c["content"], content)
                   or c.get("niche_id") != niche_id)
        if floor <= score and in_band and score > best.get(c["item_no"], (None, -1.0))[1]:
            best[c["item_no"]] = (c, score)
    ranked = sorted(best.values(), key=lambda cs: (-cs[1], cs[0]["item_no"]))
    return ranked[:limit]


def decide(write: Write, look: Lookups, *, neardup_threshold: float) -> Action:
    exact = look.live_id_by_hash(write.dedup_hash)
    if exact:
        return Dedup(exact)

    if write.external_id:
        prior = look.live_id_by_external_id(write.project_id, write.type_id, write.external_id)
        if prior:
            return Supersede(prior)

    if write.merge_mode == "canonical" and write.subject is not None:
        live = look.live_id_by_subject(write.type_id, write.subject)
        if live:
            return Supersede(live)

    # Keyed types skip trigram: the structured key (step 1) is authoritative, so
    # legitimately different entries (e.g. the same claim on a new date) are never
    # swallowed by text similarity.
    if write.merge_mode == "log" and not write.is_keyed:
        candidates = look.near_dup_candidates(write.project_id, write.type_id, write.niche_id,
                                              write.content, NEAR_DUP_CANDIDATES)
        if write.scope:
            candidates = [c for c in candidates if all(
                str((c.get("metadata") or {}).get(k) or "").strip().lower() == v
                for k, v in write.scope.items())]
        near = best_near_dup(candidates, write.content, neardup_threshold)
        if near:
            return Dedup(near[0])

    return Add()
