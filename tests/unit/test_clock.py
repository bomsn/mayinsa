"""Dates on people's own clocks."""

from __future__ import annotations

from datetime import UTC, date, datetime, time

import pytest

from mayinsa.core.clock import Clock, Due, zone
from mayinsa.core.errors import InvalidInput

PARIS, NEW_YORK = Clock("Europe/Paris"), Clock("America/New_York")
NOW = datetime(2026, 12, 24, 23, 30, tzinfo=UTC)  # already the 25th in Paris


def test_a_date_is_a_day_there():
    assert PARIS.read("today", NOW) == Due(date(2026, 12, 25))
    assert NEW_YORK.read("today", NOW) == Due(date(2026, 12, 24))
    assert NEW_YORK.read("tomorrow 09:00", NOW) == Due(date(2026, 12, 25), time(9))
    assert PARIS.read("+3d", NOW) == Due(date(2026, 12, 28))
    assert PARIS.read("2026-12-30T17:00", NOW) == Due(date(2026, 12, 30), time(17))
    assert PARIS.read("2026-12-30T17:00:00Z", NOW) == Due(date(2026, 12, 30), time(18))


def test_it_turns_overdue_when_the_day_is_over_or_at_its_time():
    assert PARIS.due(Due(date(2026, 12, 30))) == datetime(2026, 12, 30, 23, tzinfo=UTC)
    assert PARIS.due(Due(date(2026, 12, 30), time(17))) == datetime(2026, 12, 30, 16, tzinfo=UTC)


def test_nine_stays_nine_when_the_clocks_change():
    assert [PARIS.due(Due(date(2027, 3, d), time(9))).hour for d in (27, 28)] == [8, 7]
    assert [NEW_YORK.due(Due(date(2027, 11, d), time(9))).hour for d in (6, 7)] == [13, 14]


def test_an_hour_that_is_skipped_or_comes_twice():
    # 02:30 on 28 March 2027 does not exist in Paris; 01:30 on 7 November comes twice in New York
    assert PARIS.due(Due(date(2027, 3, 28), time(2, 30))) == datetime(2027, 3, 28, 1, 30, tzinfo=UTC)
    assert NEW_YORK.due(Due(date(2027, 11, 7), time(1, 30))) == datetime(2027, 11, 7, 5, 30, tzinfo=UTC)


@pytest.mark.parametrize("wrong", ["", "soon", "2026-13-01", "12/30/2026", "today at 5", "+99999d",
                                   "1999-01-01", "2026-12-30 25:00"])
def test_anything_else_is_refused_with_how_to_write_it(wrong):
    with pytest.raises(InvalidInput, match="write"):
        PARIS.read(wrong, NOW)


def test_a_clock_nobody_has():
    for wrong in ("Mars/Base", "../etc/passwd", ""):
        with pytest.raises(InvalidInput, match="time zone"):
            zone(wrong)
