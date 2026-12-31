"""Scenario suite plumbing: a fresh project per scenario, and a scoreboard printed after every
run."""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path

import pytest

from .adapter import Memory

_outcomes: dict[str, dict[str, str]] = defaultdict(dict)  # capability -> {test: outcome}


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "capability(name): the product capability a scenario exercises")


def pytest_collection_modifyitems(config, items):
    for item in items:
        if Path(str(item.fspath)).parent != Path(__file__).parent:
            continue
        marker = item.get_closest_marker("capability")
        item.user_properties.append(("capability", marker.args[0] if marker else "uncategorized"))


def pytest_runtest_logreport(report):
    capability = dict(report.user_properties).get("capability")
    if capability is None:
        return  # not a scenario
    # The call phase decides the outcome; setup only counts when it didn't get that far.
    if report.when != "call" and not (report.when == "setup" and not report.passed):
        return
    if report.skipped:
        outcome = "skipped"
    else:
        outcome = "pass" if report.passed else "FAIL"
    _outcomes[capability][report.nodeid.rsplit("::", 1)[-1]] = outcome


def pytest_terminal_summary(terminalreporter):
    if not _outcomes:
        return
    tr = terminalreporter
    by_store: dict[str, list[str]] = defaultdict(list)
    for results in _outcomes.values():
        for name, outcome in results.items():
            store = name.rsplit("[", 1)[1].rstrip("]") if name.endswith("]") else "postgres"
            by_store[store].append(outcome)
    tr.section("scenario scoreboard: " + ", ".join(
        f"{store} {sum(o == 'pass' for o in outs)}/{len(outs)} pass"
        for store, outs in sorted(by_store.items())))
    for capability in sorted(_outcomes):
        results = _outcomes[capability]
        ok = sum(o == "pass" for o in results.values())
        tr.write_line(f"{capability:<13} {ok}/{len(results)}")
        for name, outcome in sorted(results.items()):
            tr.write_line(f"    {outcome:<10} {name}")


@pytest.fixture()
def mem(db):
    m = Memory.create()
    yield m
    m.drop()
