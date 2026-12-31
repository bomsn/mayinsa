"""The single shared core. All interfaces (MCP, HTTP, CLI) call into here.

No LLM is used in any read or write path — intelligence is structural
(taxonomy + per-type surfacing policy + deterministic dedup/supersession +
Postgres text relevance).
"""
