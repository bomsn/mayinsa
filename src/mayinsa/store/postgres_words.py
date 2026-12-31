"""How Postgres says what both stores are asked in the same words (spelling.py)."""

from __future__ import annotations

import re
from typing import Any

from psycopg.types.json import Json

from .spelling import Spelling

_NAMED = re.compile(r"(?<!:):([a-z_]+)")  # not the second half of a cast


class PgSpelling(Spelling):
    def _said(self, sql: str) -> str:
        return _NAMED.sub(r"%(\1)s", sql)

    def among(self, column: str, name: str) -> str:
        return f"{column} = ANY(:{name})"

    def has(self, column: str, name: str) -> str:
        return f"strpos(lower({column}), lower(:{name})) > 0"

    def as_json(self, value: Any) -> Any:
        return Json(value)
