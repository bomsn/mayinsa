"""CLI runner for Mayinsa P6 retrieval-tier evaluation (`python -m evals.run`)."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from .retrieval import HorizonResult, render_markdown, run_horizon, to_dict

ROOT = Path(__file__).resolve().parent.parent
RESULTS_DIR = Path(__file__).resolve().parent / "results"


def _git_sha() -> str | None:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, stderr=subprocess.DEVNULL
        ).decode().strip()
    except Exception:  # noqa: BLE001
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Mayinsa P6 retrieval-tier evaluation.")
    parser.add_argument("--stores", default="sqlite,postgres",
                        help="comma-separated stores: sqlite,postgres (default: sqlite,postgres)")
    parser.add_argument("--horizons", default="1m,6m",
                        help="comma-separated horizons: 1m,6m (default: 1m,6m)")
    parser.add_argument("--seed", type=int, default=42, help="deterministic RNG seed")
    parser.add_argument("--postgres-url", default=os.environ.get("TEST_DATABASE_URL"),
                        help="Postgres `_test` URL (default: $TEST_DATABASE_URL)")
    parser.add_argument("--write-results", action="store_true",
                        help="write evals/results/retrieval_latest.json and evals/results/RETRIEVAL.md")
    args = parser.parse_args(argv)

    stores = [s.strip() for s in args.stores.split(",") if s.strip()]
    horizons = [h.strip() for h in args.horizons.split(",") if h.strip()]

    results: list[HorizonResult] = []
    for store in stores:
        if store == "postgres" and not args.postgres_url:
            print("error: postgres requested but --postgres-url / TEST_DATABASE_URL is not set",
                  file=sys.stderr)
            return 2
        for horizon in horizons:
            print(f"Running {store} / {horizon} (seed={args.seed})...", flush=True)
            res = run_horizon(store, horizon, seed=args.seed, postgres_url=args.postgres_url)
            results.append(res)
            failed = [c.name for c in res.capabilities if not c.passed]
            print(f"  done in {res.seed_seconds}s: {res.total_writes} writes, "
                  f"{res.live_items_after_seed} live, failed={failed}", flush=True)

    sha = _git_sha()
    md = render_markdown(results, commit_sha=sha)
    if args.write_results:
        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        (RESULTS_DIR / "retrieval_latest.json").write_text(
            json.dumps({**to_dict(results), "commit": sha}, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        (RESULTS_DIR / "RETRIEVAL.md").write_text(md, encoding="utf-8", newline="\n")
        print(f"Wrote {RESULTS_DIR / 'RETRIEVAL.md'} and retrieval_latest.json", flush=True)
    else:
        print()
        print(md)

    any_failed = any(not c.passed for r in results for c in r.capabilities)
    return 1 if any_failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
