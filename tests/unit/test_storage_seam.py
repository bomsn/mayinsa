"""The storage seam stays a seam: core logic reaches the database only through the
Store protocol, and the decision modules import no driver at all.

Server-only modules (accounts, OAuth state, counts and timings) own Postgres SQL
on purpose and are listed explicitly; anything else importing a driver is a leak that
would break the SQLite store.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

_CORE = Path(__file__).resolve().parents[2] / "src" / "mayinsa" / "core"
_SERVER_ONLY = {"account_end.py", "account_mail.py", "accounts.py", "agent_keys.py",
                "faults.py", "oauth_state.py", "tally.py", "timings.py", "tool_calls.py", "workspaces.py"}
_DRIVER_IMPORTS = ("import psycopg", "from psycopg", "from ..db import", "import sqlite3")


def test_core_modules_reach_storage_only_through_the_store():
    leaks = [
        f"{path.name}: {line.strip()}"
        for path in sorted(_CORE.glob("*.py")) if path.name not in _SERVER_ONLY
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip().startswith(_DRIVER_IMPORTS)
    ]
    assert leaks == []


def test_decision_modules_load_no_driver():
    probe = ("import sys; import mayinsa.core.merge, mayinsa.core.pack, "
             "mayinsa.core.trigram, mayinsa.core.budget, mayinsa.core.hygiene, "
             "mayinsa.core.dedup, mayinsa.core.ranking, mayinsa.core.kinds, mayinsa.core.refs; "
             "print(sorted(m for m in sys.modules if m.split('.')[0] in ('psycopg', 'sqlite3')))")
    out = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"
