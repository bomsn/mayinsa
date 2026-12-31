"""Who is calling: the authenticated caller, carried from the auth edge to the core.

Provenance must come from the credential, never from tool arguments. The model writes
the arguments, so a memory saying who wrote it is only trustworthy if the server fills
that in. The auth middleware sets the caller once per request, and the write path reads
it here. asyncio.to_thread copies contextvars, so the value reaches the worker thread a
tool call runs in.
"""

from __future__ import annotations

import hmac
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Iterator


@dataclass(frozen=True)
class Caller:
    # Who: "user:<id>" for an OAuth subject, "token" for the static shared bearer.
    actor: str | None = None
    # Authenticated tenant user UUID when hosted multi-tenancy applies (None = unscoped/local).
    user_id: str | None = None
    # The workspace this request works in: what row security matches. Always set with
    # user_id (core/workspaces.py); a person without one is refused, never unscoped.
    workspace_id: str | None = None
    # Which agent client: the OAuth client's registered name, else the request's User-Agent.
    client: str | None = None
    # Which named agent (handle, e.g. "support-bot"): pinned in local client config or on
    # a hosted per-agent key; never taken from tool arguments.
    agent: str | None = None
    # The area (its path, e.g. "support" or "support/billing") this caller works in:
    # remember() and context()/session() default here on non-global projects unless
    # another is named ("/" is the whole project).
    default_niche: str | None = None
    # Optional default project pinned on a hosted per-agent key.
    default_project: str | None = None
    # How it signed in, when it did: the connection, and what that one registered for, which
    # decides what it reaches (extensions.Connection).
    connection: str | None = None
    scope: str | None = None
    # What the app itself holds and the server doesn't keep: its key, or the secret in its
    # sign-in tokens. None for the static shared bearer, which the server does keep.
    held: str | None = field(default=None, repr=False, compare=False)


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


def same_secret(given: str, ours: str) -> bool:
    """Compared in a time that says nothing. As bytes: letters outside ASCII are only a
    wrong answer, and `compare_digest` would fail on them."""
    return hmac.compare_digest(given.encode("utf-8", "surrogatepass"), ours.encode("utf-8"))
