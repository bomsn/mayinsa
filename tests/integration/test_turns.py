"""One workspace never holds all of the server's threads."""

from __future__ import annotations

import asyncio
import dataclasses

import pytest

from mayinsa import identity
from mayinsa.config import get_settings
from mayinsa.interfaces import turns


def _at_once(monkeypatch, *workspaces: str | None) -> dict[str | None, int]:
    """The most calls of each that ran at the same moment."""
    small = dataclasses.replace(get_settings(), max_workers=4)
    monkeypatch.setattr(turns, "get_settings", lambda: small)
    running = dict.fromkeys(workspaces, 0)
    most = dict(running)

    async def works(whose: str | None) -> None:
        async with turns.turn(whose):
            running[whose] += 1
            most[whose] = max(most[whose], running[whose])
            await asyncio.sleep(0.01)
            running[whose] -= 1

    async def all_of_them() -> None:
        await asyncio.wait_for(asyncio.gather(*(works(w) for w in workspaces for _ in range(9))), 20)

    asyncio.run(all_of_them())
    return most


def test_one_takes_half_and_leaves_the_rest_to_others(monkeypatch):
    assert _at_once(monkeypatch, "emma", "noah") == {"emma": 2, "noah": 2}


def test_a_server_without_accounts_makes_nobody_wait(monkeypatch):
    assert _at_once(monkeypatch, None) == {None: 9}


def test_a_call_that_fails_gives_its_turn_back(monkeypatch):
    def breaks() -> None:
        raise ValueError

    async def many() -> None:
        with identity.acting_as(identity.Caller(user_id="u", workspace_id="w")):
            for _ in range(20):
                with pytest.raises(ValueError):
                    await asyncio.wait_for(turns.in_thread(breaks), 5)

    asyncio.run(many())
