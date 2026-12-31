"""How a person gets in: with an email address and a password, unless an extension brings
another way, which then also decides whether a browser that signed in may stay in, and what a
connected app holds."""

from __future__ import annotations

import secrets
from collections.abc import Callable
from typing import Protocol

from fastapi import Request
from fastapi.responses import Response


class AppSecret(Protocol):
    """Something of its own that every request of a connected app carries (``Caller.held``)."""

    def new(self) -> str | None: ...

    def lock(self, secret: str | None, code: str, client_id: str) -> str | None:
        """How it waits beside the one-time ``code`` until the app comes for its first token."""

    def unlock(self, kept: str, code: str, client_id: str) -> str | None: ...

    def renewal(self, secret: str | None) -> str:
        """A renewal token that carries it on."""

    def inside(self, renewal_token: str) -> str | None: ...


class _NoSecret:
    """Nothing is locked for an app here, so it holds nothing but its tokens."""

    def new(self) -> None:
        return None

    def lock(self, secret: str | None, code: str, client_id: str) -> None:
        return None

    def unlock(self, kept: str, code: str, client_id: str) -> None:
        return None

    def renewal(self, secret: str | None) -> str:
        return secrets.token_urlsafe(32)

    def inside(self, renewal_token: str) -> None:
        return None


class Entrance(Protocol):
    app_secret: AppSecret
    # Where its own pages are. Tries there are counted per network address, as at every sign-in.
    paths: tuple[str, ...]
    # Whether an app somebody said yes to before is connected again without asking.
    connects_silently: bool

    def still_open(self, request: Request, user: dict) -> bool:
        """Whether this browser, whose sign-in as ``user`` is good, may go on."""

    def ask(self, request: Request, back_to: str) -> Response | None:
        """The page that lets a person in, who then goes on to ``back_to``. None: this
        server's own."""

    def app_connected(self, request: Request, user: dict, client_id: str, secret: str | None
                      ) -> Callable[[], object] | None:
        """An app was allowed in. ``secret`` is a new one of ``app_secret``, and nobody can say
        it again later. Whatever it raises stops the connection. The answer: what is left to do
        once the app has its own."""

    def opens_for(self, workspace_id: str, secret: str | None) -> bool:
        """Whether an app that is known here can read what is kept in the workspace with what
        it holds. One that can't has to be connected again."""

    def turned_away(self, workspace_id: str, name: str | None, *, by_choice: bool) -> None:
        """An app somebody connected once was refused. ``name``: None when it gave none.
        ``by_choice``: its person ended the connection."""


class _Password:
    app_secret = _NoSecret()
    paths: tuple[str, ...] = ()
    connects_silently = True

    def still_open(self, request: Request, user: dict) -> bool:
        return True

    def ask(self, request: Request, back_to: str) -> Response | None:
        return None

    def app_connected(self, request: Request, user: dict, client_id: str, secret: str | None
                      ) -> None:
        return None

    def opens_for(self, workspace_id: str, secret: str | None) -> bool:
        return True

    def turned_away(self, workspace_id: str, name: str | None, *, by_choice: bool) -> None:
        return None


_now: Entrance = _Password()


def now() -> Entrance:
    return _now


def use(another: Entrance | None) -> None:
    """Called once, while the server starts. None: the password again."""
    global _now
    _now = another or _Password()
