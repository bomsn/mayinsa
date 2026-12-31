"""Who gets the page and who gets the line."""

from __future__ import annotations

import pytest

from mayinsa.interfaces.notices import wants_page


@pytest.mark.parametrize("path, accept, page", [
    ("/login", "*/*", True),
    ("/token", "application/json", False),
    ("/token", "Text/HTML,application/xhtml+xml", True),
    # a program is answered as one, whatever it says it accepts
    ("/mcp/", "text/html", False),
    ("/v1/context", "text/html", False),
    ("/app/api/items", "text/html", False),
])
def test_a_person_gets_a_page_and_a_program_a_line(path, accept, page):
    assert wants_page(path, accept) is page
