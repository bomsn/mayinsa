"""What the request being served has cost so far, and which route it belongs to.

One meter per request, found through a context variable, so the database layer can count
its queries without knowing about HTTP. Worker threads see the same meter: they are given
a copy of the context, and the copy holds the same object.
"""

from __future__ import annotations

import contextlib
import time
from collections.abc import Iterator, MutableMapping
from contextvars import ContextVar
from typing import Any

NO_ROUTE = "(no route)"  # no such address, or refused before a route was looked up
# Anybody can send a word of their own as the method; it must not become a route of its own.
_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})


class Meter:
    def __init__(self, scope: MutableMapping[str, Any]) -> None:
        self._scope = scope
        self._started = time.perf_counter()
        self.queries = 0
        self.tool: str | None = None  # the MCP tool, once it is known
        self.failed = False  # on our side: a tool that fails still answers 200

    def route(self) -> str:
        """The route as it is written in the code, never the address asked for: an address
        can hold a project's name."""
        method = self._scope.get("method", "")
        method = method if method in _METHODS else "OTHER"
        path = getattr(self._scope.get("route"), "path", None)
        if self._scope.get("path", "").startswith("/mcp"):
            path = "/mcp"
        elif self._scope.get("path", "").startswith("/assets/"):
            path = "/assets"
        name = f"{method} {path or NO_ROUTE}"
        return f"{name} {self.tool}" if self.tool else name

    def ms(self) -> int:
        return round((time.perf_counter() - self._started) * 1000)


_meter: ContextVar[Meter | None] = ContextVar("mayinsa_meter", default=None)


def current() -> Meter | None:
    return _meter.get()


@contextlib.contextmanager
def metered(scope: MutableMapping[str, Any]) -> Iterator[Meter]:
    meter = Meter(scope)
    token = _meter.set(meter)
    try:
        yield meter
    finally:
        _meter.reset(token)


def count_query() -> None:
    meter = _meter.get()
    if meter is not None:
        meter.queries += 1
