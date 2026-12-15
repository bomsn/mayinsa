"""End-to-end SQLite integration smoke check for the P6 retrieval evaluation suite."""

from __future__ import annotations

import pytest

from evals.retrieval import render_markdown, run_horizon


@pytest.mark.sqlite_only
def test_eval_retrieval_1m_sqlite_passes_all_capabilities():
    res = run_horizon("sqlite", "1m", seed=42)
    failed = [c.name for c in res.capabilities if not c.passed]
    assert failed == [], failed
    limits = {c.name: c for c in res.capabilities if c.is_limit_probe}
    assert "limit_unkeyed_paraphrase_contradiction" in limits
    assert "limit_cross_store_stemmer_parity" in limits
    md = render_markdown([res], commit_sha="test")
    assert "Mayinsa P6 Retrieval-Tier Evaluation Results" in md
    assert "HONEST LIMIT" in md
