"""Content-log parser: pipe-delimited ledger format (no leading pipe; platform/account)."""

from __future__ import annotations

from mayinsa.importer.content_ledger import _parse_content_log

_SAMPLE = """# Content log
Schema: ...
## Entries

2026-06-30 | reddit/devhandle | value-first comment | source-level view vs VendorX | brand-in-text, no link | saves: pending
2026-07-01 | x/founderhandle | free-tool | know the instant an AI sends a visitor | link in post body; https://x.com/a/1 | saves: pending
not a ledger line, ignored
2026-07-08 | blog/acme | data-drop | ~151k cited sources, 5 engines by source type | published url | views: pending
"""


def test_parses_content_log_rows():
    rows = _parse_content_log(_SAMPLE)
    assert len(rows) == 3

    r0 = rows[0]
    assert r0["date"] == "2026-06-30"
    assert r0["platform"] == "reddit" and r0["identity"] == "devhandle"
    assert r0["lever"] == "value-first comment"
    assert "source-level view" in r0["claim"]           # finding -> claim (dedup key)
    assert "no link" in r0["link_placement"]
    assert "pending" in r0["outcome"]

    # platform/account split; single-segment platform has empty identity dropped
    assert rows[1]["platform"] == "x" and rows[1]["identity"] == "founderhandle"


def test_ignores_non_ledger_lines():
    rows = _parse_content_log("just prose\n# heading\n- a bullet\n")
    assert rows == []
