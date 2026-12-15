# Mayinsa Evaluation Suite

Every public claim Mayinsa makes must be reproducible from code in this folder.

## Two tiers

1. **Retrieval Tier (`evals/retrieval.py` — shipped, zero LLM spend):**
   Deterministic multi-horizon benchmark running real `mayinsa.core.service` calls against
   both **SQLite** and **Postgres** at two simulated multi-agent history lengths:
   - `1m`: ~1 month (~230 writes, 4 departments)
   - `6m`: ~6 months (~1,060 writes, 6 departments, exceeding `PINNED_MAX_RULES` and hook caps)

   Measures 12 capabilities:
   - Rule-in-force recall and zero-silent-drop (project-wide, department, and `SessionStart` hook)
   - Authority guard (agent proposals never auto-pinned; privilege escalations blocked)
   - Superseded and retired exclusion from default reads (`context`, `session`, `search_memory`)
   - Multi-hop (3–4 hop) supersede and merge resolution to live head
   - Complete keyset-paged listing with exact counts vs naive top-10 truncation
   - Exact ROI ranking with separate unscored block
   - Exact recall-resave dedup and reworded near-duplicate detection
   - **Honest limit:** zero-vocabulary-overlap keyless contradictions (explicitly reported)
   - Verbatim rule rationale (`+why` / `body`) and dead-end recall
   - Cross-department and private-recipient isolation
   - Coordination board + handoff hook byte budget (`<= 9,000` UTF-8 bytes), `PostToolUse` JSON, and strict read-only preservation of stale leases
   - **Honest limit:** cross-store stemmer difference (Postgres Snowball vs SQLite Porter)

   **Reproduce:**
   ```bash
   # SQLite only (zero external services):
   python -m evals.run --stores sqlite --horizons 1m,6m

   # Both SQLite and Postgres (requires a `_test` Postgres database):
   TEST_DATABASE_URL="postgresql://mayinsa:mayinsa@127.0.0.1:5433/mayinsa_test" \
     python -m evals.run --stores sqlite,postgres --horizons 1m,6m --write-results
   ```

   Published output: [results/RETRIEVAL.md](results/RETRIEVAL.md) and
   [results/retrieval_latest.json](results/retrieval_latest.json).

2. **Agent & Longitudinal Tier ([PREREGISTRATION.md](PREREGISTRATION.md) — pre-registered, not yet executed):**
   Multi-session agent comparison (no memory vs Markdown+grep vs Salvor-style repo Markdown brain vs Mayinsa)
   with paired seeds, matched budgets, and deterministic task scoring. Pre-registered before any run so
   null or losing results are published with the same prominence as wins.
