"""Pure DB-free unit checks for the P6 retrieval evaluation suite (`evals/`)."""

from __future__ import annotations

import pytest

from evals.corpus import HORIZONS, build_corpus
from evals.retrieval import (
    CapabilityMetric,
    HorizonResult,
    LatencyStats,
    _check_test_postgres_url,
    render_markdown,
)


def test_eval_corpus_is_deterministic_and_non_empty():
    a = build_corpus("1m", seed=42)
    b = build_corpus("1m", seed=42)
    assert a == b
    assert len(a.live_rules) == HORIZONS["1m"].rules_live
    assert len(a.items) == (
        HORIZONS["1m"].items_open_scored
        + HORIZONS["1m"].items_open_unscored
        + HORIZONS["1m"].items_closed
    )
    assert len(a.paraphrase_probes) >= 3


def test_postgres_eval_guard_refuses_non_test_db_and_non_postgres_schemes():
    _check_test_postgres_url("postgresql://u:p@127.0.0.1:5433/mayinsa_test")
    _check_test_postgres_url("postgres://u:p@127.0.0.1:5433/custom_test")
    with pytest.raises(ValueError, match="non-Postgres"):
        _check_test_postgres_url("sqlite:///tmp/foo_test")
    with pytest.raises(ValueError, match="_test"):
        _check_test_postgres_url("postgresql://u:p@127.0.0.1:5433/mayinsa")


def test_render_markdown_formats_pass_and_limit_rows():
    fake = HorizonResult(
        store="sqlite",
        horizon="1m",
        horizon_label="~1 month",
        seed=42,
        total_writes=10,
        live_items_after_seed=8,
        seed_seconds=0.1,
        capabilities=[
            CapabilityMetric("rules_recall_zero_silent_drop", True, 1.0, "ok", {}),
            CapabilityMetric("limit_unkeyed_paraphrase_contradiction", True, 0.0,
                             "HONEST LIMIT: 0/3", {}, is_limit_probe=True),
        ],
        latencies=[LatencyStats("context", 2, 1.0, 1.5, 1.5)],
    )
    md = render_markdown([fake], commit_sha="abc1234")
    assert "Mayinsa P6 Retrieval-Tier Evaluation Results" in md
    assert "PASS (100%)" in md
    assert "LIMIT (0%)" in md
    assert "HONEST LIMIT" in md
