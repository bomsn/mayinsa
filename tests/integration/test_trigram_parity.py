"""The Python trigram port must give Postgres' own similarity() answers, so a threshold
means the same thing whichever store scores it."""

from __future__ import annotations

import itertools

import pytest

from mayinsa.core.trigram import similarity
from mayinsa.db import fetch_one
from tests.scenarios.generators import ideas, notes

pytestmark = pytest.mark.postgres_only  # holds the Python trigram port to Postgres' pg_trgm

_EDGE = [
    "", "a", "ab", "!!!", "snake_case_name", "C++ & C#", "e-mail: x@y.io", "2026-10-04",
    "Café déjà vu", "STRASSE straße", "naïve résumé", "数据 驱动", "emoji 🚀 launch",
    "  leading and trailing  ", "Tab\tseparated\nlines", "o'reilly's", "AI/ML", "v1.2.3",
    "aaaa aaaa aaaa", "The quick brown fox", "the QUICK brown FOX!",
]


def _pairs() -> list[tuple[str, str]]:
    pool = ideas(12, seed=5)
    generated = [i.text for i in pool] + [i.reworded for i in pool] + notes(6, seed=2)
    edge = list(itertools.combinations(_EDGE, 2)) + list(itertools.product(_EDGE, generated[::5]))
    return edge + list(itertools.combinations(generated, 2))[::7]


@pytest.mark.parametrize("a,b", _pairs())
def test_python_similarity_matches_pg_trgm(db, a, b):
    pg = float(fetch_one("SELECT similarity(%s, %s) AS s", (a, b))["s"])
    assert similarity(a, b) == pytest.approx(pg, abs=1e-6)


def test_test_database_locale_supports_parity(db):
    """The parity above only holds on a UTF-8 ctype; the server warns at startup otherwise."""
    from mayinsa.store.postgres import text_locale_warning

    assert text_locale_warning() is None
