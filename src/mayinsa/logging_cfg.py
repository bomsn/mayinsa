"""Stdlib logging: what a line may hold, structured JSON, and the request's id.

A log is read by whoever runs the server, so nothing a person stored may reach it. An
error's own words are left out (a database repeats the text it failed on, a validator the
value it refused): its type and the lines of code it passed through say where to look. The
words of another package are left out too, for the same reason.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import traceback
from contextvars import ContextVar
from datetime import datetime, timezone

from . import names

request_id_var: ContextVar[str | None] = ContextVar("mayinsa_request_id", default=None)

_EXTRA_FIELDS = ("route", "status", "ms", "queries", "user_id")


def error_name(error: BaseException) -> str:
    """The type of an error, and for a database's the names of ours that it broke: a code, a
    table, a rule. Never its message, which repeats the row."""
    diag = getattr(error, "diag", None)
    ours = [getattr(error, "sqlstate", None), getattr(diag, "table_name", None),
            getattr(diag, "constraint_name", None)]
    known = " ".join(str(x) for x in ours if x)
    return f"{type(error).__name__} ({known})" if known else type(error).__name__


def what_failed(error: BaseException) -> str:
    """Our own words about a step that failed, or a database's error without its words."""
    if hasattr(error, "sqlstate") or isinstance(error, sqlite3.Error):
        return error_name(error)
    return f"{type(error).__name__}: {error}"


def error_without_words(error: BaseException | None) -> str:
    """The error, what it came from, and the lines each passed through."""
    parts, seen = [], set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        lines = [f"{f.filename}:{f.lineno} {f.name}"
                 for f in traceback.extract_tb(error.__traceback__, limit=-12)]
        parts.append(" < ".join([error_name(error), *reversed(lines)]))
        error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
    return "; from ".join(parts)


def words(record: logging.LogRecord) -> str:
    """What our own code said; for another package's line, only where it was said."""
    if record.name.startswith(names.APP):
        return record.getMessage()
    return f"{record.module}:{record.lineno} {record.funcName}"


class TextFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        line = f"{record.levelname}:{record.name}:{words(record)}"
        if record.exc_info:
            line += f" [{error_without_words(record.exc_info[1])}]"
        return line


class JsonFormatter(logging.Formatter):
    """Compact single-line JSON log formatter without external dependencies."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": words(record),
        }
        rid = request_id_var.get()
        if rid:
            payload["request_id"] = rid
        for key in _EXTRA_FIELDS:
            val = getattr(record, key, None)
            if val is not None:
                payload[key] = val
        if record.exc_info:
            payload["exc"] = error_without_words(record.exc_info[1])
        return json.dumps(payload, default=str, ensure_ascii=True)


def configure_logging(level: str = "INFO", fmt: str = "text") -> None:
    """Configure root logger with either compact text or single-line JSON output."""
    lvl = getattr(logging, (level or "INFO").upper(), logging.INFO)
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter() if (fmt or "").strip().lower() == "json"
                         else TextFormatter())
    logging.basicConfig(level=lvl, handlers=[handler], force=True)
