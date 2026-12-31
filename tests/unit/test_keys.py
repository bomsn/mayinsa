"""What a key means in an area: plain logic, no store."""

from __future__ import annotations

import pytest

from mayinsa.core import keys


def _at(*places):
    return [{"id": place or "project", "niche": place} for place in places]


@pytest.mark.parametrize(("held_at", "written_at", "meant"), [
    ((None,), "gtm/reddit", "project"),           # what holds everywhere, corrected from inside
    (("gtm",), "gtm/reddit", "gtm"),
    (("gtm", None), "gtm/reddit", "gtm"),         # the nearest above
    (("gtm/reddit", "gtm", None), "gtm/reddit", "gtm/reddit"),
    (("gtm/reddit",), None, "gtm/reddit"),        # one below: it is what was meant
    (("gtm/reddit", "blog"), None, None),         # two below: neither is
    (("gtm/reddit",), "blog", None),              # beside: another thing
    (("gtm/reddit",), "gtm/red", None),           # a path that only begins alike
    ((), "blog", None)])
def test_what_a_key_means_in_an_area(held_at, written_at, meant):
    found = keys.meant(_at(*held_at), written_at)
    assert (found and found["id"]) == meant
