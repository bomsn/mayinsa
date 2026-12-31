"""What a failure leaves behind: its name, its type and its place, never its words."""

from __future__ import annotations

import logging

import psycopg
import pytest

from mayinsa import extras, logging_cfg, metering
from mayinsa.core import faults
from mayinsa.core.tally import MOST_KEYS, Tally

SECRET = "the launch moved to the ninth"


@pytest.fixture(autouse=True)
def _nothing_waiting():
    faults.tally._waiting.clear()
    faults._said.clear()
    yield
    faults.tally._waiting.clear()
    faults._said.clear()


def _caught(error: BaseException, cause: BaseException | None = None) -> BaseException:
    try:
        if cause is not None:
            raise error from cause
        raise error
    except type(error) as e:
        return e


@pytest.mark.parametrize("error, away", [
    (psycopg.OperationalError("gone"), True),
    (psycopg.InterfaceError("closed"), True),
    (psycopg.errors.QueryCanceled("too slow"), True),  # it did not answer in time
    (_caught(RuntimeError("x"), psycopg.OperationalError("gone")), True),
    (ExceptionGroup("two", [ValueError("x"), psycopg.OperationalError("gone")]), True),
    (psycopg.errors.UndefinedColumn("a fault of ours"), False),
    (psycopg.errors.UniqueViolation("already there"), False),
    (ValueError("x"), False),
    (None, False),
])
def test_an_outage_is_told_from_a_mistake(error, away):
    assert faults.is_database_away(error) is away


def test_a_report_holds_no_word_of_the_error_or_the_address(caplog):
    error = _caught(psycopg.errors.UniqueViolation(f"Key (content)=({SECRET}) already exists"))
    scope = {"method": "GET", "path": f"/v1/{SECRET}", "query_string": SECRET.encode()}
    with metering.metered(scope), caplog.at_level("WARNING", logger="mayinsa"):
        faults.report(faults.Fault.REQUEST, error)
        faults.report(faults.Fault.REQUEST, error)
    ((key, times),) = faults.tally.waiting().items()
    assert times == (2,)  # counted each time, said once
    assert key[1:3] == ("request failed", "UniqueViolation")
    assert key[4] == "GET (no route)"
    assert len(caplog.records) == 1
    assert SECRET not in str(key) + caplog.text


def test_the_place_is_the_deepest_line_of_our_own():
    with pytest.raises(extras.MissingExtra) as raised:
        extras.need("no_such_package", extras.SERVER, "this test")
    assert faults._place(raised.value.__traceback__).startswith("extras.py:")


@pytest.mark.parametrize("formatter", [logging_cfg.JsonFormatter(), logging_cfg.TextFormatter()])
def test_a_log_line_names_the_error_and_leaves_its_words_out(formatter):
    error = _caught(RuntimeError(SECRET), ValueError(SECRET))
    record = logging.LogRecord("mayinsa", logging.ERROR, __file__, 1, "it failed", (),
                               (type(error), error, error.__traceback__))
    line = formatter.format(record)
    assert "it failed" in line and "RuntimeError" in line and "from ValueError" in line
    assert "test_faults.py" in line and "\n" not in line
    assert SECRET not in line


def test_another_packages_words_are_left_out():
    record = logging.LogRecord("mcp.server", logging.INFO, "/x/server.py", 453,
                               "Tool %r failed: %r", ("remember", SECRET), None, "call")
    assert logging_cfg.words(record) == "server:453 call"


@pytest.mark.parametrize("method, path, route", [
    ("GET", "/reset-password", "GET (no route)"),  # refused before a route was found
    ("ANYTHING", "/x", "OTHER (no route)"),
    ("POST", "/mcp/", "POST /mcp"),
    ("GET", "/assets/app.js", "GET /assets"),
])
def test_a_route_is_never_what_somebody_typed(method, path, route):
    with metering.metered({"method": method, "path": path}) as meter:
        assert meter.route() == route


def test_a_tally_nobody_writes_out_stays_small():
    tally = Tally(lambda taken: None)
    for n in range(MOST_KEYS + 5):
        tally.add(n, 1)
    tally.add(0, 1)  # a key it knows is still counted
    assert len(tally.waiting()) == MOST_KEYS and tally.waiting()[0] == (2,)


def test_what_is_added_during_a_write_waits_for_the_next():
    written = []

    def write(taken):
        written.append(dict(taken))
        tally.add("a", 1, 10)

    tally = Tally(write)
    tally.add("a", 1, 5)
    tally.write_out()
    assert written == [{"a": (1, 5)}] and tally.waiting() == {"a": (1, 10)}
