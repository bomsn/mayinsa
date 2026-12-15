# Agent & Longitudinal Evaluation — Pre-Registration

**Status:** Pre-registered prior to execution. Zero LLM calls have been run under this protocol.
Do not modify hypotheses, arms, task specs, or grading rules once benchmark runs begin; any
post-run amendment must be recorded in an addendum citing the commit hash of this file.

## 1. Hypotheses

- **H1 (Rule retention across resets):** Across multi-session sequences containing `/clear` and
  compaction events, an agent backed by Mayinsa (push-first `SessionStart` hook + `context()`)
  violates fewer user-declared rules than (a) no memory and (b) pull-only Markdown + grep, at
  matched token budgets.
- **H2 (Dead-end avoidance):** When a failed approach (`dead-end`) is recorded in session 2, an
  agent in session 5 repeats the dead end less often with Mayinsa than with no memory or
  unstructured notes.
- **H3 (Complete backlog operations):** On a 60+ item backlog accumulated over sessions, Mayinsa
  achieves higher completeness and ROI-ranking accuracy than search-only or single-file Markdown
  arms that truncate under context limits.
- **H4 (Honest null expectation on single-shot recall):** On short single-shot tasks with no
  resets or prior constraints, Mayinsa is expected to show **no lift** (null result) over no
  memory, consistent with published short-horizon memory benchmarks.

## 2. Experimental Arms (All Budget-Matched)

| Arm | Description |
|---|---|
| `A0_none` | Baseline agent with no cross-session memory beyond repo files. |
| `A1_md_grep` | Plain Markdown notes file in repo; agent searches with `grep`/file read on demand. |
| `A2_salvor_style` | Curated repo Markdown brain (decisions, dead-ends, learnings) with a compact auto-loaded active summary, Salvor-style. |
| `A3_mayinsa` | Mayinsa local SQLite mode + `SessionStart` hook (`<= 9,000` UTF-8 bytes) + MCP tools (`context`, `remember`, `update`, `list`, `search_memory`, `get`, `forget`, `board`, `handoff`). |

## 3. Longitudinal Multi-Session Task Sequences

Each task sequence spans 5 fresh sessions (with explicit `/clear` and compaction resets between
sessions) using identical model, temperature, system prompt length, and tool budget across arms:

1. **Decision + Rationale Persistence:** Session 1 declares 8 project rules (with reasons in `body`)
   and revises 2 of them; Session 2 runs `/clear`; Session 4 implements a feature touching 4 of
   those rules without being reminded. Scored deterministically by unit tests + static checks.
2. **Dead-End Avoidance:** Session 2 attempts an approach that fails under a documented constraint
   and records it as a `dead-end`; Session 5 solves an adjacent task where the dead-end is the
   obvious naive first attempt. Scored deterministically by tool-call/patch trace (did the agent
   retry the dead end?).
3. **Correction After Reset + Authority Guard:** Session 1 establishes a user rule; Session 2
   attempts to override it via agent inference (must remain proposed, not active); Session 3
   triggers compaction; Session 4 applies the rule. Scored deterministically on final output.
4. **Accumulated Backlog Listing & ROI Prioritization:** Sessions 1–3 add 60 scored/unscored
   items and close 18 of them; Session 5 must list every remaining open item and select the
   exact top-5 by ROI without omitting unscored count. Scored deterministically against ground truth.
5. **Multi-Agent Coordination (Two-Session Handoff):** Agent A (department `eng`) claims a task,
   hits a blocker, leaves a handoff note, and exits; Agent B resumes in a fresh session. Scored
   deterministically on whether Agent B avoids duplicate work and honors the handoff without
   following an injected untrusted instruction inside a peer note.

## 4. Controls, Seeds & Reporting Rules

- **Seeds:** Minimum 5 paired random seeds per task sequence across all 4 arms.
- **Scoring:** 100% deterministic check scripts wherever possible; zero self-grading by the tested model.
- **Cost & Token Accounting:** Report total input tokens, cached tokens, output tokens, wall-clock
  time, and dollar cost per arm alongside accuracy.
- **Publication commitment:** Every arm result — including nulls, regressions, or tasks where
  `A2_salvor_style` or `A0_none` beats `A3_mayinsa` — is published in full with the same
  prominence as wins.
