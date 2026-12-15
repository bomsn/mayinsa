"""Who is calling: the authenticated caller, carried from the auth edge to the core.

Provenance must come from the credential, never from tool arguments. The model writes
the arguments, so a memory saying who wrote it is only trustworthy if the server fills
that in. The auth middleware sets the caller once per request, and the write path reads
it here. asyncio.to_thread copies contextvars, so the value reaches the worker thread a
tool call runs in.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Iterator


@dataclass(frozen=True)
class Caller:
    # Who: "user:<id>" for an OAuth subject, "token" for the static shared bearer.
    actor: str | None = None
    # Authenticated tenant user UUID when hosted multi-tenancy applies (None = unscoped/local).
    user_id: str | None = None
    # Which agent client: the OAuth client's registered name, else the request's User-Agent.
    client: str | None = None
    # Which named agent (handle, e.g. "support-bot"): pinned in local client config or on
    # a hosted per-agent key; never taken from tool arguments.
    agent: str | None = None
    # Default department (niche path, e.g. "support" or "support/billing") pinned for this
    # caller: remember() and context()/session() default here on non-global projects unless
    # overridden (niche="/" targets project-wide).
    default_niche: str | None = None
    # Optional default project pinned on a hosted per-agent key.
    default_project: str | None = None


_current: ContextVar[Caller | None] = ContextVar("fg_caller", default=None)


def current() -> Caller | None:
    return _current.get()


@contextmanager
def acting_as(caller: Caller | None) -> Iterator[None]:
    token = _current.set(caller)
    try:
        yield
    finally:
        _current.reset(token)
