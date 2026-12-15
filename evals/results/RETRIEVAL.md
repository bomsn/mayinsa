# Mayinsa P6 Retrieval-Tier Evaluation Results

Deterministic, zero-LLM retrieval and coordination benchmark run on real SQLite and Postgres stores at ~1-month (`1m`) and ~6-month (`6m`) simulated multi-agent histories.

- **Commit:** `4ca0edb`
- **LLM calls / API spend:** `0` (`$0.00`)
- **Reproduce:** `python -m evals.run --stores sqlite` (or set `TEST_DATABASE_URL` and run `python -m evals.run --stores sqlite,postgres --write-results`)

## Capability Matrix

| Capability | sqlite `1m` | sqlite `6m` | postgres `1m` | postgres `6m` |
|---|---|---|---|---|
| `rules_recall_zero_silent_drop` | PASS (100%) | PASS (100%) | PASS (100%) | PASS (100%) |
| `authority_guard` | PASS (100%) | PASS (100%) | PASS (100%) | PASS (100%) |
| `superseded_and_retired_exclusion` | PASS (100%) | PASS (100%) | PASS (100%) | PASS (100%) |
| `multihop_resolution` | PASS (100%) | PASS (100%) | PASS (100%) | PASS (100%) |
| `complete_counted_listing` | PASS (100%) | PASS (100%) | PASS (100%) | PASS (100%) |
| `exact_roi_ranking` | PASS (100%) | PASS (100%) | PASS (100%) | PASS (100%) |
| `dedup_and_similar_detection` | PASS (100%) | PASS (100%) | PASS (100%) | PASS (100%) |
| `limit_unkeyed_paraphrase_contradiction` | LIMIT (0%) | LIMIT (0%) | LIMIT (0%) | LIMIT (0%) |
| `rationale_and_dead_end_recall` | PASS (100%) | PASS (100%) | PASS (100%) | PASS (100%) |
| `department_and_recipient_isolation` | PASS (100%) | PASS (100%) | PASS (100%) | PASS (100%) |
| `coordination_and_hook_budget` | PASS (100%) | PASS (100%) | PASS (100%) | PASS (100%) |
| `limit_cross_store_stemmer_parity` | LIMIT (0%) | LIMIT (0%) | LIMIT (100%) | LIMIT (100%) |

## Detailed Findings & Honest Limits

### SQLITE -- `1m` (~1 month (~230 writes), seed=42)

- **Writes seeded:** 233 in 0.74s (160 live items after supersessions/merges/closes)

| Capability | Result | Details |
|---|---|---|
| `rules_recall_zero_silent_drop` | **PASS** | 4/4 dept scopes + project-wide + session-start (0 silent drops; held_back=0) |
| `authority_guard` | **PASS** | 0/5 agent proposals auto-pinned; 3/3 agent privilege escalations blocked |
| `superseded_and_retired_exclusion` | **PASS** | 0 leaks across 15 superseded/retired default-read probes |
| `multihop_resolution` | **PASS** | 15/15 1-3 hop supersede/merge references resolved to head |
| `complete_counted_listing` | **PASS** | 40/40 open items across 1 page(s) (0 dupes, max 1784 tok/page; naive top-10 would recall 25.0%) |
| `exact_roi_ranking` | **PASS** | 25/25 scored items (exact ROI order); 15/15 unscored separated |
| `dedup_and_similar_detection` | **PASS** | recall-resave dedup 12/12 (100%), reworded similar/dedup 12/12, distinct false-positive dedups=0 |
| `limit_unkeyed_paraphrase_contradiction` | **LIMIT** | HONEST LIMIT: 0/3 zero-overlap keyless contradictions caught by lexical/trigram dedup (expected 0; subject keys are required for keyless semantic contradictions) |
| `rationale_and_dead_end_recall` | **PASS** | reasons verbatim 10/10; dead ends recalled on query 12/12 |
| `department_and_recipient_isolation` | **PASS** | 0/6 cross-department or private-recipient leaks |
| `coordination_and_hook_budget` | **PASS** | session-start 4222/9000 B, hook check 1274 B (PostToolUse JSON 1370 B), 2/2 stale leases untouched |
| `limit_cross_store_stemmer_parity` | **LIMIT** | HONEST LIMIT (sqlite): single-term query 'week' vs 'weekly' -> MISS (SQLite Porter) |

| Operation | Samples | p50 (ms) | p95 (ms) | max (ms) |
|---|---:|---:|---:|---:|
| `remember` | 200 | 3.21 | 5.60 | 9.61 |
| `context` | 6 | 2.52 | 3.13 | 3.13 |
| `session_hook` | 2 | 1.50 | 1.53 | 1.53 |
| `list_page` | 1 | 2.32 | 2.32 | 2.32 |
| `search_memory` | 24 | 1.57 | 3.53 | 4.03 |
| `get` | 15 | 0.24 | 0.35 | 1.38 |
| `board_show` | 1 | 0.50 | 0.50 | 0.50 |
| `handoff_list` | 1 | 0.26 | 0.26 | 0.26 |

### SQLITE -- `6m` (~6 months (~1,080 writes), seed=42)

- **Writes seeded:** 1063 in 7.73s (750 live items after supersessions/merges/closes)

| Capability | Result | Details |
|---|---|---|
| `rules_recall_zero_silent_drop` | **PASS** | 6/6 dept scopes + project-wide + session-start (0 silent drops; held_back=8) |
| `authority_guard` | **PASS** | 0/16 agent proposals auto-pinned; 3/3 agent privilege escalations blocked |
| `superseded_and_retired_exclusion` | **PASS** | 0 leaks across 25 superseded/retired default-read probes |
| `multihop_resolution` | **PASS** | 42/42 1-3 hop supersede/merge references resolved to head |
| `complete_counted_listing` | **PASS** | 200/200 open items across 5 page(s) (0 dupes, max 1996 tok/page; naive top-10 would recall 5.0%) |
| `exact_roi_ranking` | **PASS** | 60/60 scored items (exact ROI order); 140/140 unscored separated |
| `dedup_and_similar_detection` | **PASS** | recall-resave dedup 12/12 (100%), reworded similar/dedup 12/12, distinct false-positive dedups=0 |
| `limit_unkeyed_paraphrase_contradiction` | **LIMIT** | HONEST LIMIT: 0/3 zero-overlap keyless contradictions caught by lexical/trigram dedup (expected 0; subject keys are required for keyless semantic contradictions) |
| `rationale_and_dead_end_recall` | **PASS** | reasons verbatim 10/10; dead ends recalled on query 12/12 |
| `department_and_recipient_isolation` | **PASS** | 0/6 cross-department or private-recipient leaks |
| `coordination_and_hook_budget` | **PASS** | session-start 7464/9000 B, hook check 1760 B (PostToolUse JSON 1860 B), 6/6 stale leases untouched |
| `limit_cross_store_stemmer_parity` | **LIMIT** | HONEST LIMIT (sqlite): single-term query 'week' vs 'weekly' -> MISS (SQLite Porter) |

| Operation | Samples | p50 (ms) | p95 (ms) | max (ms) |
|---|---:|---:|---:|---:|
| `remember` | 914 | 5.51 | 20.55 | 121.02 |
| `context` | 8 | 26.93 | 88.64 | 88.64 |
| `session_hook` | 2 | 11.07 | 19.00 | 19.00 |
| `list_page` | 5 | 19.06 | 33.81 | 33.81 |
| `search_memory` | 27 | 14.53 | 27.70 | 31.19 |
| `get` | 42 | 2.05 | 6.85 | 9.06 |
| `board_show` | 1 | 0.84 | 0.84 | 0.84 |
| `handoff_list` | 1 | 0.25 | 0.25 | 0.25 |

### POSTGRES -- `1m` (~1 month (~230 writes), seed=42)

- **Writes seeded:** 233 in 1.57s (160 live items after supersessions/merges/closes)

| Capability | Result | Details |
|---|---|---|
| `rules_recall_zero_silent_drop` | **PASS** | 4/4 dept scopes + project-wide + session-start (0 silent drops; held_back=0) |
| `authority_guard` | **PASS** | 0/5 agent proposals auto-pinned; 3/3 agent privilege escalations blocked |
| `superseded_and_retired_exclusion` | **PASS** | 0 leaks across 15 superseded/retired default-read probes |
| `multihop_resolution` | **PASS** | 15/15 1-3 hop supersede/merge references resolved to head |
| `complete_counted_listing` | **PASS** | 40/40 open items across 1 page(s) (0 dupes, max 1784 tok/page; naive top-10 would recall 25.0%) |
| `exact_roi_ranking` | **PASS** | 25/25 scored items (exact ROI order); 15/15 unscored separated |
| `dedup_and_similar_detection` | **PASS** | recall-resave dedup 12/12 (100%), reworded similar/dedup 12/12, distinct false-positive dedups=0 |
| `limit_unkeyed_paraphrase_contradiction` | **LIMIT** | HONEST LIMIT: 0/3 zero-overlap keyless contradictions caught by lexical/trigram dedup (expected 0; subject keys are required for keyless semantic contradictions) |
| `rationale_and_dead_end_recall` | **PASS** | reasons verbatim 10/10; dead ends recalled on query 12/12 |
| `department_and_recipient_isolation` | **PASS** | 0/6 cross-department or private-recipient leaks |
| `coordination_and_hook_budget` | **PASS** | session-start 4222/9000 B, hook check 1274 B (PostToolUse JSON 1370 B), 2/2 stale leases untouched |
| `limit_cross_store_stemmer_parity` | **LIMIT** | HONEST LIMIT (postgres): single-term query 'week' vs 'weekly' -> MATCH (Postgres Snowball) |

| Operation | Samples | p50 (ms) | p95 (ms) | max (ms) |
|---|---:|---:|---:|---:|
| `remember` | 200 | 5.35 | 8.14 | 11.52 |
| `context` | 6 | 17.23 | 18.86 | 18.86 |
| `session_hook` | 2 | 15.44 | 17.99 | 17.99 |
| `list_page` | 1 | 8.30 | 8.30 | 8.30 |
| `search_memory` | 24 | 5.17 | 6.20 | 6.33 |
| `get` | 15 | 5.71 | 6.27 | 6.41 |
| `board_show` | 1 | 5.53 | 5.53 | 5.53 |
| `handoff_list` | 1 | 5.13 | 5.13 | 5.13 |

### POSTGRES -- `6m` (~6 months (~1,080 writes), seed=42)

- **Writes seeded:** 1063 in 8.89s (750 live items after supersessions/merges/closes)

| Capability | Result | Details |
|---|---|---|
| `rules_recall_zero_silent_drop` | **PASS** | 6/6 dept scopes + project-wide + session-start (0 silent drops; held_back=8) |
| `authority_guard` | **PASS** | 0/16 agent proposals auto-pinned; 3/3 agent privilege escalations blocked |
| `superseded_and_retired_exclusion` | **PASS** | 0 leaks across 25 superseded/retired default-read probes |
| `multihop_resolution` | **PASS** | 42/42 1-3 hop supersede/merge references resolved to head |
| `complete_counted_listing` | **PASS** | 200/200 open items across 5 page(s) (0 dupes, max 1996 tok/page; naive top-10 would recall 5.0%) |
| `exact_roi_ranking` | **PASS** | 60/60 scored items (exact ROI order); 140/140 unscored separated |
| `dedup_and_similar_detection` | **PASS** | recall-resave dedup 12/12 (100%), reworded similar/dedup 12/12, distinct false-positive dedups=0 |
| `limit_unkeyed_paraphrase_contradiction` | **LIMIT** | HONEST LIMIT: 0/3 zero-overlap keyless contradictions caught by lexical/trigram dedup (expected 0; subject keys are required for keyless semantic contradictions) |
| `rationale_and_dead_end_recall` | **PASS** | reasons verbatim 10/10; dead ends recalled on query 12/12 |
| `department_and_recipient_isolation` | **PASS** | 0/6 cross-department or private-recipient leaks |
| `coordination_and_hook_budget` | **PASS** | session-start 7464/9000 B, hook check 1760 B (PostToolUse JSON 1860 B), 6/6 stale leases untouched |
| `limit_cross_store_stemmer_parity` | **LIMIT** | HONEST LIMIT (postgres): single-term query 'week' vs 'weekly' -> MATCH (Postgres Snowball) |

| Operation | Samples | p50 (ms) | p95 (ms) | max (ms) |
|---|---:|---:|---:|---:|
| `remember` | 914 | 7.40 | 21.59 | 50.78 |
| `context` | 8 | 23.63 | 55.80 | 55.80 |
| `session_hook` | 2 | 31.10 | 38.07 | 38.07 |
| `list_page` | 5 | 8.14 | 9.14 | 9.14 |
| `search_memory` | 27 | 13.24 | 20.06 | 20.35 |
| `get` | 42 | 5.92 | 8.09 | 10.02 |
| `board_show` | 1 | 13.41 | 13.41 | 13.41 |
| `handoff_list` | 1 | 16.63 | 16.63 | 16.63 |

## Documented Limits & Null Results

1. **Keyless zero-overlap contradictions (`limit_unkeyed_paraphrase_contradiction`):** Lexical + trigram similarity catches exact resaves (100%) and reworded restatements sharing domain vocabulary, NOT two contradictory statements with zero shared words and no subject key (`0/3`). That is the designed boundary of zero-LLM storage: canonical rules require a subject key (e.g. `topic`, `aspect`) so updates supersede deterministically.
2. **Cross-store stemmer difference (`limit_cross_store_stemmer_parity`):** Postgres uses the Snowball English stemmer (`week` matches `weekly`), whereas SQLite FTS5 uses Porter (`week` does not stem to `weekly`). Both outcomes are measured and reported openly above.
3. **What this tier does NOT prove:** Retrieval correctness does not prove end-to-end agent task lift when an LLM drives tool calls across sessions. That belongs to the pre-registered Agent Tier (`evals/PREREGISTRATION.md`).
