"""A missing database must not turn half the suite into a quiet pass."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
NEEDS_POSTGRES = "tests/integration/test_migrations.py::test_a_deletion_never_reads_a_whole_table_to_find_what_points_at_it"
NOBODY_LISTENS = "postgresql://x:x@127.0.0.1:1/nothing_test"


@pytest.mark.parametrize(("no_skips", "ends"), [("", 0), ("1", 1)])
def test_a_skip_fails_the_run_only_when_asked_to(no_skips, ends):
    env = {**os.environ, "TEST_DATABASE_URL": NOBODY_LISTENS, "TEST_NO_SKIPS": no_skips}
    run = subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", NEEDS_POSTGRES],
                         cwd=ROOT, env=env, capture_output=True, text=True)
    assert run.returncode == ends, run.stdout
    assert ("1 skipped" in run.stdout) == (not no_skips)
