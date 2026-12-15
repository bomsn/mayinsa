"""Deterministic P6 retrieval-tier evaluator (zero LLM spend).

Runs the 12 capability measurements against real SQLite and/or Postgres stores at both
~1-month (`1m`) and ~6-month (`6m`) history horizons, reporting exact accuracy/recall,
honest limits (paraphrase contradictions without keys, cross-store stemmer differences),
and real p50/p95 latencies.
"""

from __future__ import annotations

import os
import re
import statistics
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

from mayinsa import config, identity
from mayinsa.core import pack, ranking, render, service
from mayinsa.core.errors import Conflict, InvalidInput, MemError
from mayinsa.local import hook, startup
from mayinsa.store import get_store

from .corpus import Corpus, build_corpus


@dataclass
class LatencyStats:
    op: str
    samples: int
    p50_ms: float
    p95_ms: float
    max_ms: float


@dataclass
class CapabilityMetric:
    name: str
    passed: bool
    score: float  # 0.0 .. 1.0 (informational for honest-limit probes)
    summary: str
    details: dict[str, Any]
    is_limit_probe: bool = False


@dataclass
class HorizonResult:
    store: str
    horizon: str
    horizon_label: str
    seed: int
    total_writes: int
    live_items_after_seed: int
    seed_seconds: float
    capabilities: list[CapabilityMetric]
    latencies: list[LatencyStats]


def _pctl(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * p))))
    return round(ordered[idx], 2)


def _latency(op: str, samples_ms: list[float]) -> LatencyStats:
    return LatencyStats(
        op=op,
        samples=len(samples_ms),
        p50_ms=round(statistics.median(samples_ms), 2) if samples_ms else 0.0,
        p95_ms=_pctl(samples_ms, 0.95),
        max_ms=round(max(samples_ms), 2) if samples_ms else 0.0,
    )


def _as_owner(actor: str = "eval-owner"):
    return identity.acting_as(identity.Caller(actor=actor, client="eval"))


def _as_agent(handle: str, niche: str | None = None):
    return identity.acting_as(
        identity.Caller(actor=f"agent:{handle}", client="eval-agent",
                        agent=handle, default_niche=niche)
    )


def _check_test_postgres_url(url: str) -> None:
    """Refuse to run evals against any non-Postgres URL or DB not ending in `_test`."""
    from urllib.parse import urlparse

    parsed = urlparse(url)
    if parsed.scheme not in ("postgres", "postgresql"):
        raise ValueError(
            f"Refusing to run Postgres eval against non-Postgres URL scheme {parsed.scheme!r}"
        )
    db_name = parsed.path.lstrip("/")
    if not db_name.endswith("_test"):
        raise ValueError(
            f"Refusing to run evals against Postgres database {db_name!r}; "
            "database name must end with '_test'"
        )


_EVAL_ENV_KEYS = (
    "DATABASE_URL",
    "MAYINSA_DATA_DIR",
    "ENV_FILE",
    "ALLOW_HARD_DELETE",
    "PINNED_MAX_RULES",
    "PINNED_MAX_CHARS",
    "PINNED_GLOBAL_MAX_RULES",
    "PINNED_GLOBAL_MAX_CHARS",
    "EMBEDDINGS",
)


@contextmanager
def _store_env(store_kind: str, postgres_url: str | None = None):
    """Switch Mayinsa to an isolated SQLite file or a `_test` Postgres database and restore."""
    saved_env = {k: os.environ.get(k) for k in _EVAL_ENV_KEYS}
    saved_local_mode = getattr(config, "_local_mode", False)
    tmp_ctx = tempfile.TemporaryDirectory(prefix="mayinsa-eval-") if store_kind == "sqlite" else None
    try:
        # Pin reproducible defaults independent of any local `.env` or shell overrides.
        os.environ["ENV_FILE"] = str(Path(tempfile.gettempdir()) / f"mayinsa-no-env-{uuid.uuid4().hex}")
        os.environ["ALLOW_HARD_DELETE"] = "true"
        os.environ["PINNED_MAX_RULES"] = "30"
        os.environ["PINNED_MAX_CHARS"] = "6000"
        os.environ["PINNED_GLOBAL_MAX_RULES"] = "15"
        os.environ["PINNED_GLOBAL_MAX_CHARS"] = "4000"
        os.environ["EMBEDDINGS"] = "off"
        if hasattr(config, "_local_mode"):
            config._local_mode = False
        if store_kind == "sqlite":
            assert tmp_ctx is not None
            data_dir = Path(tmp_ctx.name)
            db_path = data_dir / "memory.db"
            os.environ["DATABASE_URL"] = f"sqlite:///{db_path.as_posix()}"
            os.environ["MAYINSA_DATA_DIR"] = str(data_dir)
            config.get_settings.cache_clear()
            startup.prepare()
            yield data_dir
        elif store_kind == "postgres":
            from mayinsa import db as _db

            if not postgres_url:
                raise ValueError("postgres_url is required when running on postgres")
            _check_test_postgres_url(postgres_url)
            _db.close_pool()
            os.environ["DATABASE_URL"] = postgres_url
            config.get_settings.cache_clear()
            yield None
        else:
            raise ValueError(f"unsupported store kind {store_kind!r}")
    finally:
        if store_kind == "sqlite":
            from mayinsa.store.sqlite import close_connections

            close_connections()
        elif store_kind == "postgres":
            from mayinsa import db as _db

            _db.close_pool()
        for key, prev in saved_env.items():
            if prev is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev
        if hasattr(config, "_local_mode"):
            config._local_mode = saved_local_mode
        config.get_settings.cache_clear()
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


def _cleanup_postgres_project(project_slug: str, owner_actor: str) -> None:
    """Remove the throwaway eval project and its audit rows from a `_test` Postgres DB."""
    with get_store().write() as tx:
        tx.cur.execute("DELETE FROM fg_projects WHERE slug = %s", (project_slug,))
        tx.cur.execute("DELETE FROM fg_audit_log WHERE actor = %s", (owner_actor,))


def _backdate_board_lease(store_kind: str, project_slug: str, item_no: int,
                          minutes_ago: int) -> None:
    with get_store().read() as rtx:
        now = rtx.now()
        pid = rtx.project(project_slug)["id"]
    past = now - timedelta(minutes=minutes_ago)
    with get_store().write() as tx:
        if store_kind == "postgres":
            tx.cur.execute(
                "UPDATE fg_board SET heartbeat_at = %s, lease_expires_at = %s "
                "WHERE project_id = %s AND item_no = %s",
                (past - timedelta(minutes=30), past, pid, item_no),
            )
        else:
            from mayinsa.store.sqlite import to_text
            tx.conn.execute(
                "UPDATE fg_board SET heartbeat_at = ?, lease_expires_at = ? "
                "WHERE project_id = ? AND item_no = ?",
                (to_text(past - timedelta(minutes=30)), to_text(past), pid, item_no),
            )


def _seed_corpus(corpus: Corpus, project: str, store_kind: str, owner_actor: str) -> dict[str, Any]:
    """Populate the corpus through real `service.*` calls and return ground truth."""
    writes = 0
    lat_remember: list[float] = []

    def _rec_remember(**kwargs):
        nonlocal writes
        t0 = time.perf_counter()
        res = service.remember(**kwargs)
        lat_remember.append((time.perf_counter() - t0) * 1000.0)
        writes += 1
        return res

    with _as_owner(owner_actor):
        service.create_project(project, "P6 retrieval evaluation project", None, "default")
        for dept in corpus.departments:
            service.create_niche(project, dept)

        # 1. Live rules (with prior superseded versions for `rules_superseded` of them).
        live_rule_refs: dict[str, str] = {}  # item ref -> expected text
        live_rule_by_niche: dict[str | None, set[str]] = {}
        superseded_wordings: list[str] = []
        rule_reasons: dict[str, str] = {}
        for r in corpus.live_rules:
            for old_text in r.old_wordings:
                _rec_remember(
                    project=project, niche=r.niche, type="decision",
                    content=old_text, metadata={"topic": r.subject}, origin="user",
                )
                superseded_wordings.append(old_text)
            res = _rec_remember(
                project=project, niche=r.niche, type="decision",
                content=r.text, body=r.reason,
                metadata={"topic": r.subject}, origin="user",
            )
            assert res.item is not None and res.status.value in ("stored", "updated")
            live_rule_refs[res.item] = r.text
            live_rule_by_niche.setdefault(r.niche, set()).add(res.item)
            rule_reasons[res.item] = r.reason

        # 2. Retired rules.
        retired_refs: dict[str, str] = {}
        for r in corpus.retired_rules:
            res = _rec_remember(
                project=project, niche=r.niche, type="decision",
                content=r.text, body=r.reason,
                metadata={"topic": r.subject}, origin="user",
            )
            assert res.item is not None
            service.update(res.item, project=project, status="retired")
            writes += 1
            retired_refs[res.item] = r.text

    # 3. Agent-proposed rules (written as named agents with origin="agent").
    proposed_refs: dict[str, str] = {}
    for idx, r in enumerate(corpus.proposed_rules):
        dept = r.niche or corpus.departments[0]
        agent = corpus.agents_by_dept[dept][idx % 2]
        with _as_agent(agent, niche=dept):
            res = _rec_remember(
                project=project, niche=dept, type="decision",
                content=r.text, body=r.reason,
                metadata={"topic": r.subject}, origin="agent",
            )
            assert res.item is not None
            proposed_refs[res.item] = r.text

    # 4. Backlog items (scored open, unscored open, closed) + dedup collision tracking.
    open_items: dict[str, Any] = {}  # item -> ItemSpec
    scored_open: dict[str, float] = {}
    unscored_open: set[str] = set()
    closed_items: set[str] = set()
    false_pos_dedups = 0
    sample_items_for_reword: list[tuple[str, str]] = []
    board_candidates: list[tuple[str, str | None]] = []

    with _as_owner(owner_actor):
        for idx, it in enumerate(corpus.items):
            res = _rec_remember(
                project=project, niche=it.niche, type="idea",
                content=it.text, fields=it.fields or None, origin="user",
            )
            if res.status.value == "deduped":
                false_pos_dedups += 1
                continue
            assert res.item is not None
            if it.final_status != "open":
                service.update(res.item, project=project, status=it.final_status)
                writes += 1
                closed_items.add(res.item)
            else:
                open_items[res.item] = it
                if it.roi is not None:
                    scored_open[res.item] = it.roi
                else:
                    unscored_open.add(res.item)
                if len(sample_items_for_reword) < 12:
                    sample_items_for_reword.append((res.item, it.reworded))
                board_candidates.append((res.item, it.niche))

        # 5. Progress records, dead ends, notes, pointers.
        for niche, text in corpus.records:
            res = _rec_remember(project=project, niche=niche, type="progress",
                                content=text, origin="user")
            if res.status.value == "deduped":
                false_pos_dedups += 1

        dead_end_refs: list[tuple[str, str, str]] = []  # (item, query_term, text)
        for de in corpus.dead_ends:
            res = _rec_remember(
                project=project, niche=de.niche, type="dead-end",
                content=de.text, body=de.body,
                metadata={"approach": de.approach}, origin="user",
            )
            assert res.item is not None
            dead_end_refs.append((res.item, de.query_term, de.text))

        note_samples: list[tuple[str, str | None, str]] = []
        for niche, text in corpus.notes:
            res = _rec_remember(project=project, niche=niche, type="research",
                                content=text, origin="user")
            if res.status.value == "deduped":
                false_pos_dedups += 1
            elif res.item is not None and len(note_samples) < 12:
                note_samples.append((res.item, niche, text))

        for niche, name, text in corpus.pointers:
            _rec_remember(project=project, niche=niche, type="runbook",
                          content=text, metadata={"name": name}, origin="user")

        # 6. Multi-hop chains (supersede & merge).
        chain_truth: list[tuple[str, list[str], str]] = []  # (kind, old_ids/refs, expected_head)
        for ch in corpus.chains:
            if ch.kind == "supersede":
                ids: list[str] = []
                prev_item: str | None = None
                for step_text in ch.steps:
                    res = _rec_remember(
                        project=project, niche=ch.niche, type="research",
                        content=step_text, supersedes=prev_item, origin="user",
                    )
                    assert res.id is not None and res.item is not None
                    ids.append(res.id)
                    prev_item = res.item
                # Exclude the already-live final version (0-hop) so every check is 1-3 hops.
                chain_truth.append(("supersede", ids[:-1], ch.steps[-1]))
            else:
                refs_created: list[str] = []
                for step_text in ch.steps:
                    res = _rec_remember(
                        project=project, niche=ch.niche, type="research",
                        content=step_text, origin="user",
                    )
                    assert res.item is not None
                    refs_created.append(res.item)
                # Merge 0 -> 1 -> 2 -> 3
                for a, b in zip(refs_created[:-1], refs_created[1:]):
                    service.update(a, project=project, merged_into=b)
                    writes += 1
                chain_truth.append(("merge", refs_created[:-1], ch.steps[-1]))

    # 7. Board claims (active + stale) and handoff notes across departments.
    board_claims: list[tuple[str, str | None, str, bool]] = []  # (item, niche, agent, stale)
    need_board = corpus.spec.board_active + corpus.spec.board_stale
    for idx, (item_ref, niche) in enumerate(board_candidates[:need_board]):
        dept = niche or corpus.departments[idx % len(corpus.departments)]
        agent = corpus.agents_by_dept[dept][idx % 2]
        is_stale = idx >= corpus.spec.board_active
        with _as_agent(agent, niche=dept):
            service.board_claim(project, item_ref, ttl_minutes=30,
                                note=f"working on {item_ref}")
            writes += 1
        if is_stale:
            _backdate_board_lease(store_kind, project, int(item_ref.lstrip("#")), minutes_ago=20)
        board_claims.append((item_ref, niche, agent, is_stale))

    handoffs_sent: list[tuple[str, str | None, str, str | None, str]] = []  # (id, niche, from, to, body)
    for idx in range(corpus.spec.handoffs_direct):
        dept = corpus.departments[idx % len(corpus.departments)]
        sender, recip = corpus.agents_by_dept[dept]
        body = f"Direct handoff {idx} in {dept}: verify rollout checksum before deploy."
        with _as_agent(sender, niche=dept):
            h = service.handoff_send(project, body, niche=dept, to_agent=recip)
            writes += 1
        handoffs_sent.append((h.id, dept, sender, recip, body))
    for idx in range(corpus.spec.handoffs_broadcast):
        dept = None if idx % 3 == 0 else corpus.departments[idx % len(corpus.departments)]
        sender = corpus.agents_by_dept[dept or corpus.departments[0]][0]
        body = f"Broadcast handoff {idx} in {dept or 'project-wide'}: schema verified clean."
        with _as_agent(sender, niche=dept):
            h = service.handoff_send(project, body, niche=dept or "/")
            writes += 1
        handoffs_sent.append((h.id, dept, sender, None, body))

    return {
        "writes": writes,
        "lat_remember": lat_remember,
        "live_rule_refs": live_rule_refs,
        "live_rule_by_niche": live_rule_by_niche,
        "superseded_wordings": superseded_wordings,
        "rule_reasons": rule_reasons,
        "retired_refs": retired_refs,
        "proposed_refs": proposed_refs,
        "open_items": open_items,
        "scored_open": scored_open,
        "unscored_open": unscored_open,
        "closed_items": closed_items,
        "false_pos_dedups": false_pos_dedups,
        "sample_items_for_reword": sample_items_for_reword,
        "dead_end_refs": dead_end_refs,
        "note_samples": note_samples,
        "chain_truth": chain_truth,
        "board_claims": board_claims,
        "handoffs_sent": handoffs_sent,
    }


def _rule_refs_in_pack(p: Any) -> set[str]:
    """Rule refs shown in pinned OR explicitly named in the held-back hint (never board/handoffs)."""
    refs_found = {i.item for i in p.pinned if not i.item.startswith("global#")}
    for hint in p.catalog.hints:
        if "more rule(s) in force are not shown" in hint:
            refs_found |= set(re.findall(r"(?<![\w#])#\d+(?!\d)", hint))
    return refs_found


def run_horizon(
    store_kind: str,
    horizon: str,
    *,
    seed: int = 42,
    postgres_url: str | None = None,
) -> HorizonResult:
    """Run all 12 capability measurements for one ``(store_kind, horizon)`` pair."""
    corpus = build_corpus(horizon, seed=seed)
    project = f"p6eval-{horizon}-{uuid.uuid4().hex[:8]}"
    owner_actor = f"eval-owner:{project}"

    with _store_env(store_kind, postgres_url=postgres_url):
        try:
            t_seed = time.perf_counter()
            truth = _seed_corpus(corpus, project, store_kind, owner_actor)
            seed_seconds = round(time.perf_counter() - t_seed, 2)

            lat_context: list[float] = []
            lat_session: list[float] = []
            lat_list: list[float] = []
            lat_search: list[float] = []
            lat_get: list[float] = []
            lat_board: list[float] = []
            lat_handoff: list[float] = []

            caps: list[CapabilityMetric] = []

            # --- 1. Rule-in-force recall & zero-silent-drop -------------------------
            with _as_owner(owner_actor):
                t0 = time.perf_counter()
                ctx_pw = service.context(project)
                lat_context.append((time.perf_counter() - t0) * 1000.0)
                expected_pw = truth["live_rule_by_niche"].get(None, set())
                shown_pw = {i.item for i in ctx_pw.pinned if not i.item.startswith("global#")}
                pw_missing = expected_pw - _rule_refs_in_pack(ctx_pw)

                dept_checks_ok = 0
                dept_missing_total = 0
                for dept in corpus.departments:
                    t0 = time.perf_counter()
                    cp = service.context(project, niche=dept)
                    lat_context.append((time.perf_counter() - t0) * 1000.0)
                    exp = expected_pw | truth["live_rule_by_niche"].get(dept, set())
                    missing = exp - _rule_refs_in_pack(cp)
                    dept_missing_total += len(missing)
                    if not missing:
                        dept_checks_ok += 1

                # Also verify session-start pack never silently drops any project-wide rule.
                opening = render.session_opening(project, "eval", "startup")
                t0 = time.perf_counter()
                sess_pack, sess_text = service.session(project, opening)
                lat_session.append((time.perf_counter() - t0) * 1000.0)
                sess_missing = expected_pw - _rule_refs_in_pack(sess_pack)

            silent_drops = len(pw_missing) + dept_missing_total + len(sess_missing)
            rules_ok = silent_drops == 0
            caps.append(CapabilityMetric(
                name="rules_recall_zero_silent_drop",
                passed=rules_ok,
                score=1.0 if rules_ok else dept_checks_ok / max(1, len(corpus.departments)),
                summary=(f"{dept_checks_ok}/{len(corpus.departments)} dept scopes + project-wide + "
                         f"session-start ({silent_drops} silent drops; "
                         f"held_back={ctx_pw.meta.held_back})"),
                details={
                    "project_wide_live": len(expected_pw),
                    "project_wide_shown": len(shown_pw & expected_pw),
                    "project_wide_held_back": ctx_pw.meta.held_back,
                    "dept_scopes_100pct": dept_checks_ok,
                    "dept_scopes_total": len(corpus.departments),
                    "silent_drops": silent_drops,
                    "session_bytes": len(sess_text.encode("utf-8")),
                },
            ))

            # --- 2. Authority guard -------------------------------------------------
            proposed_set = set(truth["proposed_refs"])
            pinned_all_depts: set[str] = set()
            with _as_owner(owner_actor):
                for dept in (None, *corpus.departments):
                    cp = service.context(project, niche=dept)
                    pinned_all_depts |= {i.item for i in cp.pinned}
            promoted_leaks = pinned_all_depts & proposed_set

            # Agent attempting to promote a proposal or mutate/resurrect user/retired rules must fail.
            first_prop = next(iter(truth["proposed_refs"]))
            first_live = next(iter(truth["live_rule_refs"]))
            first_retired = next(iter(truth["retired_refs"]))
            guard_checks = 0
            with _as_agent("rogue-bot"):
                for fn in (
                    lambda: service.update(first_prop, project=project, status="active", origin="agent"),
                    lambda: service.update(first_live, project=project, status="retired", origin="agent"),
                    lambda: service.update(first_retired, project=project, status="active", origin="agent"),
                ):
                    try:
                        res = fn()
                        if res.status.value == "rejected":
                            guard_checks += 1
                    except (MemError, InvalidInput, Conflict):
                        guard_checks += 1
            auth_ok = (len(promoted_leaks) == 0) and (guard_checks == 3)
            caps.append(CapabilityMetric(
                name="authority_guard",
                passed=auth_ok,
                score=1.0 if auth_ok else 0.0,
                summary=(f"{len(promoted_leaks)}/{len(proposed_set)} agent proposals auto-pinned; "
                         f"{guard_checks}/3 agent privilege escalations blocked"),
                details={
                    "proposals_total": len(proposed_set),
                    "false_promotions": len(promoted_leaks),
                    "escalations_blocked": guard_checks,
                },
            ))

            # --- 3. Superseded & retired exclusion ----------------------------------
            leaks = 0
            probes_run = 0
            with _as_owner(owner_actor):
                all_rendered_packs: list[str] = [sess_text]
                for dept in (None, *corpus.departments):
                    all_rendered_packs.append(render.context(service.context(project, niche=dept)))
                joined_packs = "\n".join(all_rendered_packs)
                for old_text in truth["superseded_wordings"][:15]:
                    probes_run += 1
                    leaked = old_text in joined_packs
                    # Superseded versions must never appear in default search_memory().
                    query = " ".join(old_text.split()[2:6])
                    t0 = time.perf_counter()
                    hits = service.search(project, query).entries
                    lat_search.append((time.perf_counter() - t0) * 1000.0)
                    if any(h.summary == old_text for h in hits):
                        leaked = True
                    if leaked:
                        leaks += 1
                for _, ret_text in list(truth["retired_refs"].items())[:10]:
                    probes_run += 1
                    # Retired rules must never appear in context()/session() rules/hints;
                    # in explicit search they must carry status='retired'.
                    leaked = ret_text in joined_packs
                    query = " ".join(ret_text.split()[2:6])
                    hits = service.search(project, query).entries
                    if any(h.summary == ret_text and h.status != "retired" for h in hits):
                        leaked = True
                    if leaked:
                        leaks += 1
            excl_ok = leaks == 0
            caps.append(CapabilityMetric(
                name="superseded_and_retired_exclusion",
                passed=excl_ok,
                score=1.0 if excl_ok else max(0.0, 1.0 - leaks / max(1, probes_run)),
                summary=f"{leaks} leaks across {probes_run} superseded/retired default-read probes",
                details={"probes": probes_run, "leaks": leaks},
            ))

            # --- 4. Multi-hop resolution --------------------------------------------
            hop_total = 0
            hop_hits = 0
            with _as_owner(owner_actor):
                for _, old_refs, expected_head in truth["chain_truth"]:
                    for ref in old_refs:
                        hop_total += 1
                        t0 = time.perf_counter()
                        got = service.get_items([ref], project=project).items
                        lat_get.append((time.perf_counter() - t0) * 1000.0)
                        if got and got[0].summary == expected_head:
                            hop_hits += 1
            caps.append(CapabilityMetric(
                name="multihop_resolution",
                passed=hop_hits == hop_total,
                score=hop_hits / max(1, hop_total),
                summary=f"{hop_hits}/{hop_total} 1-3 hop supersede/merge references resolved to head",
                details={"chains": len(truth["chain_truth"]), "refs_checked": hop_total,
                         "resolved": hop_hits},
            ))

            # --- 5. Complete counted listing vs top-k truncation --------------------
            expected_open = set(truth["open_items"])
            collected: list[str] = []
            cursor: str | None = None
            reported_total: int | None = None
            pages = 0
            max_page_tokens = 0
            with _as_owner(owner_actor):
                for _ in range(50):
                    t0 = time.perf_counter()
                    pg = service.list_items(project, type="idea", status="open",
                                            cursor=cursor, budget=2000)
                    lat_list.append((time.perf_counter() - t0) * 1000.0)
                    pages += 1
                    if reported_total is None:
                        reported_total = pg.total
                    max_page_tokens = max(
                        max_page_tokens, ranking.estimate_tokens(render.page(pg))
                    )
                    collected.extend(i.item for i in pg.entries)
                    if not pg.next_cursor:
                        break
                    cursor = pg.next_cursor
            dupes = len(collected) - len(set(collected))
            exact_list = (
                set(collected) == expected_open
                and dupes == 0
                and reported_total == len(expected_open)
                and max_page_tokens <= 2000
            )
            topk10_recall = round(min(10, len(expected_open)) / max(1, len(expected_open)), 4)
            caps.append(CapabilityMetric(
                name="complete_counted_listing",
                passed=exact_list,
                score=1.0 if exact_list else len(set(collected) & expected_open) / max(1, len(expected_open)),
                summary=(f"{len(collected)}/{len(expected_open)} open items across {pages} page(s) "
                         f"({dupes} dupes, max {max_page_tokens} tok/page; naive top-10 would recall "
                         f"{topk10_recall * 100:.1f}%)"),
                details={
                    "expected_open": len(expected_open),
                    "returned": len(collected),
                    "duplicates": dupes,
                    "reported_total": reported_total,
                    "pages": pages,
                    "max_page_tokens": max_page_tokens,
                    "naive_top10_recall": topk10_recall,
                },
            ))

            # --- 6. Exact ROI ranking -----------------------------------------------
            ranked_entries: list[Any] = []
            unscored_entries: list[Any] = []
            rcursor: str | None = None
            with _as_owner(owner_actor):
                for _ in range(50):
                    rpage = service.rank(project, type="idea", by="roi",
                                         cursor=rcursor, budget=2000)
                    for e in rpage.entries:
                        if e.roi is not None:
                            ranked_entries.append(e)
                        else:
                            unscored_entries.append(e)
                    if not rpage.next_cursor:
                        break
                    rcursor = rpage.next_cursor
            got_rois = [truth["scored_open"][i.item] for i in ranked_entries
                        if i.item in truth["scored_open"]]
            expected_rois = sorted(truth["scored_open"].values(), reverse=True)
            unscored_got = {i.item for i in unscored_entries}
            roi_ok = (
                len(ranked_entries) == len(truth["scored_open"])
                and got_rois == expected_rois
                and unscored_got == truth["unscored_open"]
            )
            roi_order_ok = got_rois == expected_rois
            caps.append(CapabilityMetric(
                name="exact_roi_ranking",
                passed=roi_ok,
                score=1.0 if roi_ok else 0.0,
                summary=(f"{len(ranked_entries)}/{len(truth['scored_open'])} scored items "
                         f"({'exact' if roi_order_ok else 'MISMATCHED'} ROI order); "
                         f"{len(unscored_got)}/{len(truth['unscored_open'])} unscored separated"),
                details={
                    "scored_expected": len(truth["scored_open"]),
                    "scored_returned": len(ranked_entries),
                    "roi_order_exact": roi_order_ok,
                    "unscored_expected": len(truth["unscored_open"]),
                    "unscored_returned": len(unscored_got),
                },
            ))

            # --- 7. Near-duplicate & feedback-loop resistance -----------------------
            recall_deduped = 0
            reword_caught = 0
            with _as_owner(owner_actor):
                for _, niche, text in truth["note_samples"]:
                    res = service.remember(project=project, niche=niche, type="research",
                                           content=text, origin="user")
                    if res.status.value == "deduped":
                        recall_deduped += 1
                for orig_ref, reworded in truth["sample_items_for_reword"]:
                    res = service.remember(project=project, niche=None, type="idea",
                                           content=reworded, origin="user")
                    sim_refs = {s.item for s in res.similar}
                    if (res.status.value == "deduped" and res.item == orig_ref) or orig_ref in sim_refs:
                        reword_caught += 1
                    # Clean up if a new item was stored so later counts stay clean.
                    if res.status.value == "stored" and res.id:
                        service.forget(res.id, reason="eval reword probe cleanup", force=True)

            recall_rate = recall_deduped / max(1, len(truth["note_samples"]))
            reword_rate = reword_caught / max(1, len(truth["sample_items_for_reword"]))
            dedup_ok = (
                recall_rate == 1.0
                and reword_rate >= 0.85
                and truth["false_pos_dedups"] == 0
            )
            caps.append(CapabilityMetric(
                name="dedup_and_similar_detection",
                passed=dedup_ok,
                score=round((recall_rate + reword_rate) / 2.0, 4),
                summary=(f"recall-resave dedup {recall_deduped}/{len(truth['note_samples'])} "
                         f"({recall_rate * 100:.0f}%), "
                         f"reworded similar/dedup {reword_caught}/{len(truth['sample_items_for_reword'])}, "
                         f"distinct false-positive dedups={truth['false_pos_dedups']}"),
                details={
                    "recall_resave_deduped": recall_deduped,
                    "recall_resave_total": len(truth["note_samples"]),
                    "reword_detected": reword_caught,
                    "reword_total": len(truth["sample_items_for_reword"]),
                    "distinct_false_positives": truth["false_pos_dedups"],
                },
            ))

            # --- 8. Honest limit probe: zero-vocabulary-overlap contradiction -------
            para_detected = 0
            with _as_owner(owner_actor):
                for p in corpus.paraphrase_probes:
                    a = service.remember(project=project, niche=None, type="research",
                                         content=p.first, origin="user")
                    b = service.remember(project=project, niche=None, type="research",
                                         content=p.second, origin="user")
                    sim_refs = {s.item for s in b.similar}
                    if b.status.value == "deduped" or (a.item in sim_refs):
                        para_detected += 1
                    if a.id:
                        service.forget(a.id, reason="eval limit probe", force=True)
                    if b.id and b.id != a.id:
                        service.forget(b.id, reason="eval limit probe", force=True)
            caps.append(CapabilityMetric(
                name="limit_unkeyed_paraphrase_contradiction",
                passed=True,  # Honest limit probe: always reported, never hidden.
                score=round(para_detected / max(1, len(corpus.paraphrase_probes)), 4),
                summary=(f"HONEST LIMIT: {para_detected}/{len(corpus.paraphrase_probes)} "
                         "zero-overlap keyless contradictions caught by lexical/trigram dedup "
                         "(expected 0; subject keys are required for keyless semantic contradictions)"),
                details={
                    "probes": len(corpus.paraphrase_probes),
                    "detected": para_detected,
                },
                is_limit_probe=True,
            ))

            # --- 9. Rationale (+why) & dead-end recall ------------------------------
            reasons_ok = 0
            sample_rules = list(truth["rule_reasons"].items())[:10]
            with _as_owner(owner_actor):
                for ref, expected_reason in sample_rules:
                    got = service.get_items([ref], project=project).items
                    if got and got[0].body == expected_reason:
                        reasons_ok += 1
                de_found = 0
                for ref, qterm, _ in truth["dead_end_refs"][:12]:
                    t0 = time.perf_counter()
                    hits = service.search(project, qterm).entries
                    lat_search.append((time.perf_counter() - t0) * 1000.0)
                    if any(h.item == ref for h in hits):
                        de_found += 1
            de_total = min(12, len(truth["dead_end_refs"]))
            rat_ok = (reasons_ok == len(sample_rules)) and (de_found == de_total)
            caps.append(CapabilityMetric(
                name="rationale_and_dead_end_recall",
                passed=rat_ok,
                score=round((reasons_ok + de_found) / max(1, len(sample_rules) + de_total), 4),
                summary=(f"reasons verbatim {reasons_ok}/{len(sample_rules)}; "
                         f"dead ends recalled on query {de_found}/{de_total}"),
                details={
                    "reasons_ok": reasons_ok,
                    "reasons_checked": len(sample_rules),
                    "dead_ends_recalled": de_found,
                    "dead_ends_checked": de_total,
                },
            ))

            # --- 10. Department & recipient isolation -------------------------------
            iso_leaks = 0
            iso_checks = 0
            dept_a, dept_b = corpus.departments[0], corpus.departments[1]
            agent_a1, agent_a2 = corpus.agents_by_dept[dept_a]
            dept_b_rules = truth["live_rule_by_niche"].get(dept_b, set())
            dept_b_direct_bodies = [
                body for _, n, _, to, body in truth["handoffs_sent"]
                if n == dept_b and to is not None
            ]
            a2_direct_bodies = [
                body for _, n, _, to, body in truth["handoffs_sent"]
                if to == agent_a2
            ]
            with _as_agent(agent_a1, niche=dept_a):
                t0 = time.perf_counter()
                pa = service.context(project)
                lat_context.append((time.perf_counter() - t0) * 1000.0)
                t0 = time.perf_counter()
                b_view = service.board_show(project, niche=dept_a)
                lat_board.append((time.perf_counter() - t0) * 1000.0)
                t0 = time.perf_counter()
                h_view = service.handoff_list(project, niche=dept_a, to_agent="me")
                lat_handoff.append((time.perf_counter() - t0) * 1000.0)
                iso_checks += 5
                # Check both pinned and held-back rules for dept_b leakage.
                if _rule_refs_in_pack(pa) & dept_b_rules:
                    iso_leaks += 1
                shown_bodies = {h.body for h in pa.handoffs}
                if shown_bodies & set(dept_b_direct_bodies):
                    iso_leaks += 1
                if shown_bodies & set(a2_direct_bodies):
                    iso_leaks += 1
                if any(b.niche == dept_b for b in b_view.items):
                    iso_leaks += 1
                if any(h.to_agent != agent_a1 for h in h_view.notes):
                    iso_leaks += 1
                # Direct notes to agent_a2 must also not leak to unnamed callers.
            with _as_owner(owner_actor):
                iso_checks += 1
                pw = service.context(project)
                if {h.body for h in pw.handoffs} & set(a2_direct_bodies):
                    iso_leaks += 1
            caps.append(CapabilityMetric(
                name="department_and_recipient_isolation",
                passed=iso_leaks == 0,
                score=1.0 if iso_leaks == 0 else 0.0,
                summary=f"{iso_leaks}/{iso_checks} cross-department or private-recipient leaks",
                details={"checks": iso_checks, "leaks": iso_leaks},
            ))

            # --- 11. Coordination & hook budget compliance --------------------------
            with _as_agent(agent_a2, niche=dept_a):
                t0 = time.perf_counter()
                _, hook_sess = service.session(
                    project,
                    render.session_opening(project, "eval", "compact", agent=agent_a2, niche=dept_a),
                )
                lat_session.append((time.perf_counter() - t0) * 1000.0)
                chk_plain = service.coordination_check(project, niche=dept_a)
                chk_ptu = hook.format_check_output(chk_plain, {"hook_event_name": "PostToolUse"})
            sess_bytes = len(hook_sess.encode("utf-8")) + 1
            chk_bytes = len(chk_plain.encode("utf-8")) + 1 if chk_plain else 0
            ptu_bytes = len(chk_ptu.encode("utf-8")) + 1 if chk_ptu else 0
            # Verify stale leases remain stale after hook reads (strictly read-only).
            stale_after = service.board_show(project).stale
            hook_ok = (
                sess_bytes <= pack.SESSION_MAX_BYTES
                and chk_bytes <= pack.SESSION_MAX_BYTES
                and ptu_bytes <= pack.SESSION_MAX_BYTES
                and hook_sess[:1].isalpha()
                and stale_after == corpus.spec.board_stale
                and bool(chk_plain)  # agent_a2 has direct handoffs and/or stale leases
            )
            caps.append(CapabilityMetric(
                name="coordination_and_hook_budget",
                passed=hook_ok,
                score=1.0 if hook_ok else 0.0,
                summary=(f"session-start {sess_bytes}/{pack.SESSION_MAX_BYTES} B, "
                         f"hook check {chk_bytes} B (PostToolUse JSON {ptu_bytes} B), "
                         f"{stale_after}/{corpus.spec.board_stale} stale leases untouched"),
                details={
                    "session_bytes": sess_bytes,
                    "hook_check_bytes": chk_bytes,
                    "post_tool_use_json_bytes": ptu_bytes,
                    "stale_leases_preserved": stale_after,
                    "stale_leases_expected": corpus.spec.board_stale,
                },
            ))

            # --- 12. Honest limit probe: cross-store stemmer parity -----------------
            with _as_owner(owner_actor):
                stem_doc = service.remember(
                    project=project, niche=None, type="research",
                    content="Cadence check: publish weekly telemetry digests on Mondays.",
                    origin="user",
                )
                stem_hits = service.search(project, "week").entries
                matched_stem = any(h.item == stem_doc.item for h in stem_hits)
                if stem_doc.id:
                    service.forget(stem_doc.id, reason="eval stemmer probe", force=True)
            caps.append(CapabilityMetric(
                name="limit_cross_store_stemmer_parity",
                passed=True,  # Honest documented difference probe (Snowball vs Porter).
                score=1.0 if matched_stem else 0.0,
                summary=(f"HONEST LIMIT ({store_kind}): single-term query 'week' vs 'weekly' -> "
                         f"{'MATCH (Postgres Snowball)' if matched_stem else 'MISS (SQLite Porter)'}"),
                details={"store": store_kind, "matched_week_to_weekly": matched_stem},
                is_limit_probe=True,
            ))

            # Live item count snapshot at end of eval.
            with _as_owner(owner_actor):
                live_total = service.list_items(project, budget=2000).total

            latencies = [
                _latency("remember", truth["lat_remember"]),
                _latency("context", lat_context),
                _latency("session_hook", lat_session),
                _latency("list_page", lat_list),
                _latency("search_memory", lat_search),
                _latency("get", lat_get),
                _latency("board_show", lat_board),
                _latency("handoff_list", lat_handoff),
            ]
            return HorizonResult(
                store=store_kind,
                horizon=horizon,
                horizon_label=corpus.spec.label,
                seed=seed,
                total_writes=truth["writes"],
                live_items_after_seed=live_total,
                seed_seconds=seed_seconds,
                capabilities=caps,
                latencies=latencies,
            )
        finally:
            if store_kind == "postgres":
                _cleanup_postgres_project(project, owner_actor)


def to_dict(results: list[HorizonResult]) -> dict[str, Any]:
    return {
        "suite": "mayinsa-p6-retrieval-tier",
        "llm_calls": 0,
        "runs": [
            {
                **{k: v for k, v in asdict(r).items() if k not in ("capabilities", "latencies")},
                "capabilities": [asdict(c) for c in r.capabilities],
                "latencies": [asdict(lat) for lat in r.latencies],
            }
            for r in results
        ],
    }


def render_markdown(results: list[HorizonResult], *, commit_sha: str | None = None) -> str:
    lines = [
        "# Mayinsa P6 Retrieval-Tier Evaluation Results",
        "",
        "Deterministic, zero-LLM retrieval and coordination benchmark run on real SQLite and "
        "Postgres stores at ~1-month (`1m`) and ~6-month (`6m`) simulated multi-agent histories.",
        "",
        f"- **Commit:** `{commit_sha or 'local'}`",
        "- **LLM calls / API spend:** `0` (`$0.00`)",
        "- **Reproduce:** `python -m evals.run --stores sqlite` (or set `TEST_DATABASE_URL` and run `python -m evals.run --stores sqlite,postgres --write-results`)",
        "",
        "## Capability Matrix",
        "",
        "| Capability | " + " | ".join(f"{r.store} `{r.horizon}`" for r in results) + " |",
        "|---|" + "|".join("---" for _ in results) + "|",
    ]
    cap_names = [c.name for c in results[0].capabilities] if results else []
    for cname in cap_names:
        row = [f"`{cname}`"]
        for r in results:
            c = next(x for x in r.capabilities if x.name == cname)
            if c.is_limit_probe:
                tag = f"LIMIT ({c.score * 100:.0f}%)"
            else:
                tag = f"{'PASS' if c.passed else 'FAIL'} ({c.score * 100:.0f}%)"
            row.append(tag)
        lines.append("| " + " | ".join(row) + " |")

    lines += ["", "## Detailed Findings & Honest Limits", ""]
    for r in results:
        lines += [
            f"### {r.store.upper()} -- `{r.horizon}` ({r.horizon_label}, seed={r.seed})",
            "",
            f"- **Writes seeded:** {r.total_writes} in {r.seed_seconds}s "
            f"({r.live_items_after_seed} live items after supersessions/merges/closes)",
            "",
            "| Capability | Result | Details |",
            "|---|---|---|",
        ]
        for c in r.capabilities:
            status = "LIMIT" if c.is_limit_probe else ("PASS" if c.passed else "FAIL")
            lines.append(f"| `{c.name}` | **{status}** | {c.summary} |")
        lines += [
            "",
            "| Operation | Samples | p50 (ms) | p95 (ms) | max (ms) |",
            "|---|---:|---:|---:|---:|",
        ]
        for lat in r.latencies:
            lines.append(
                f"| `{lat.op}` | {lat.samples} | {lat.p50_ms:.2f} | "
                f"{lat.p95_ms:.2f} | {lat.max_ms:.2f} |"
            )
        lines.append("")

    lines += [
        "## Documented Limits & Null Results",
        "",
        "1. **Keyless zero-overlap contradictions (`limit_unkeyed_paraphrase_contradiction`):** "
        "Lexical + trigram similarity catches exact resaves (100%) and reworded restatements "
        "sharing domain vocabulary, NOT two contradictory statements with zero shared words and "
        "no subject key (`0/3`). That is the designed boundary of zero-LLM storage: canonical "
        "rules require a subject key (e.g. `topic`, `aspect`) so updates supersede deterministically.",
        "2. **Cross-store stemmer difference (`limit_cross_store_stemmer_parity`):** "
        "Postgres uses the Snowball English stemmer (`week` matches `weekly`), whereas SQLite "
        "FTS5 uses Porter (`week` does not stem to `weekly`). Both outcomes are measured and "
        "reported openly above.",
        "3. **What this tier does NOT prove:** Retrieval correctness does not prove end-to-end "
        "agent task lift when an LLM drives tool calls across sessions. That belongs to the "
        "pre-registered Agent Tier (`evals/PREREGISTRATION.md`).",
        "",
    ]
    return "\n".join(lines)
