"""Scenario suite plumbing: a fresh project per scenario, the baseline ratchet, and a
scoreboard printed after every run.

The ratchet: ``baseline.json`` lists the scenarios this build is known to fail, with
the reason. They run as strict xfail, so the suite stays green while the gaps are
real. When one starts passing, strict xfail turns it red until its entry is deleted,
so the baseline can only shrink and a fixed capability can't silently regress.

A known gap must also fail the KNOWN way: by default an ``Unsupported`` capability or
an unmet assertion, or the exception its entry names in ``raises``. Failing any other
way (a regression ``TypeError``, a database error) is reported as a real failure.
"""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path

import pytest

from mayinsa.core.errors import NotFound

from .adapter import Memory, Unsupported

_BASELINE = Path(__file__).with_name("baseline.json")
_outcomes: dict[str, dict[str, str]] = defaultdict(dict)  # capability -> {test: outcome}
_KNOWN_FAILURES = {"Unsupported": Unsupported, "AssertionError": AssertionError,
                   "NotFound": NotFound}


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "capability(name): the product capability a scenario exercises")


def pytest_collection_modifyitems(config, items):
    expected = json.loads(_BASELINE.read_text(encoding="utf-8"))["expected_failures"]
    for item in items:
        if Path(str(item.fspath)).parent != _BASELINE.parent:
            continue
        marker = item.get_closest_marker("capability")
        item.user_properties.append(("capability", marker.args[0] if marker else "uncategorized"))
        entry = expected.get(item.originalname)  # a known gap is a gap on every store
        if entry:
            raises = tuple(_KNOWN_FAILURES[n] for n in entry.get("raises", ["Unsupported", "AssertionError"]))
            item.add_marker(pytest.mark.xfail(strict=True, raises=raises,
                                              reason=f"baseline: {entry['reason']}"))


def pytest_runtest_logreport(report):
    capability = dict(report.user_properties).get("capability")
    if capability is None:
        return  # not a scenario
    # The call phase decides the outcome; setup only counts when it didn't get that far.
    if report.when != "call" and not (report.when == "setup" and not report.passed):
        return
    if hasattr(report, "wasxfail"):
        outcome = "known gap"
    elif "XPASS(strict)" in str(report.longrepr or ""):
        outcome = "FIXED: update baseline.json"
    elif report.skipped:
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
