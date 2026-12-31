"""A local server's readiness: one attempt to prepare the store at a time, a call that
waits for it can be cancelled without leaving work behind, and a failure is tried again
by the next call, never by a call the client already gave up on."""

from __future__ import annotations

import threading
import time

import anyio

from mayinsa.interfaces.mcp_server import Readiness


class Prepare:
    """A stand-in for local.startup.prepare: takes ``seconds``, then gives the next
    outcome (the last one repeats)."""

    def __init__(self, outcomes: list[str | None], seconds: float) -> None:
        self.outcomes, self.seconds = outcomes, seconds
        self.calls: list[bool] = []

    def __call__(self, first: bool) -> str | None:
        self.calls.append(first)
        time.sleep(self.seconds)
        return self.outcomes[min(len(self.calls), len(self.outcomes)) - 1]


async def test_calls_while_an_attempt_runs_wait_for_it_and_start_none_of_their_own():
    prepare = Prepare([None], seconds=0.4)
    ready = Readiness(prepare)
    outcomes: list[str | None] = []

    async def call() -> None:
        outcomes.append(await ready.wait())

    async with anyio.create_task_group() as tg:
        for _ in range(5):
            tg.start_soon(call)
    assert outcomes == [None] * 5 and prepare.calls == [True]
    assert await ready.wait() is None and prepare.calls == [True]  # ready: no more attempts


async def test_cancelled_calls_leave_nothing_behind_and_a_failure_is_retried_once():
    prepare = Prepare(["the start lock is held", None], seconds=0.4)
    ready = Readiness(prepare)
    with anyio.move_on_after(0.1):  # the client gives up on three calls
        async with anyio.create_task_group() as tg:
            for _ in range(3):
                tg.start_soon(ready.wait)
    await anyio.sleep(0.8)  # the attempt in flight ends, failed
    assert prepare.calls == [True]  # the abandoned calls started nothing of their own
    assert await ready.wait() is None  # a live call tries again, and that attempt succeeds
    assert prepare.calls == [True, False]


async def test_a_call_waits_at_most_its_limit_and_the_attempt_carries_on():
    """A start may wait minutes (another process's migration); a client gives a call a
    minute. The call is answered in words before then, and the next call picks the same
    attempt up."""
    prepare = Prepare([None], seconds=0.6)
    ready = Readiness(prepare)
    started = time.monotonic()
    said = await ready.wait(limit=0.15)
    assert time.monotonic() - started < 0.5
    assert said is not None and "still being prepared" in said and "call again" in said
    assert await ready.wait() is None and prepare.calls == [True]  # the one attempt, done
    assert Readiness.CALL_WAIT_SECONDS < 60  # under Codex's tool_timeout_sec default


async def test_a_failed_attempt_is_answered_and_the_next_call_tries_again():
    prepare = Prepare(["SchemaTooNew: level 99", "SchemaTooNew: level 99", None], seconds=0)
    ready = Readiness(prepare)
    assert await ready.wait() == "SchemaTooNew: level 99"
    assert await ready.wait() == "SchemaTooNew: level 99"
    assert await ready.wait() is None
    assert prepare.calls == [True, False, False]


def test_attempts_run_on_daemon_threads():
    """A daemon thread never keeps the process alive after its client has gone."""
    started = threading.Event()
    seen: list[bool] = []

    def prepare(first: bool) -> None:
        seen.append(threading.current_thread().daemon)
        started.set()

    Readiness(prepare).start()
    assert started.wait(5) and seen == [True]
