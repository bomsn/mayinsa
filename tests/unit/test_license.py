"""The license the package ships is the official FSL-1.1-ALv2 text, filled in, and the
package metadata names the same license.

The LICENSE file is the template from github.com/getsentry/fsl.software with only its
Notice line filled in: everything else must stay the published text word for word, or
the file would no longer be the license its name and metadata claim."""

import hashlib
import re
import tomllib
from pathlib import Path

from packaging.licenses import canonicalize_license_expression

ROOT = Path(__file__).resolve().parents[2]
LICENSE = ROOT / "LICENSE"

SPDX_ID = "FSL-1.1-ALv2"
# sha256 of FSL-1.1-ALv2.template.md (getsentry/fsl.software, main, 3,751 bytes), the
# file every FSL-1.1-ALv2 project fills in.
TEMPLATE_SHA256 = "36b6082235c0a2105174927fc57cc6ae9c41f45a08af2bdcaee18a8dace56177"
TEMPLATE_NOTICE = "Copyright ${year} ${licensor name}"
NOTICE = re.compile(r"^Copyright (\d{4}(?:-\d{4})?) (\S.*\S|\S)$")


def _text() -> str:
    raw = LICENSE.read_bytes()
    assert b"\r" not in raw, "LICENSE must keep LF line ends, as published"
    return raw.decode("ascii")


def _notice_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith("Copyright ")]


def test_the_license_is_the_official_template_with_only_the_notice_filled_in():
    text = _text()
    notices = _notice_lines(text)
    assert len(notices) == 1, notices
    restored = text.replace(notices[0], TEMPLATE_NOTICE, 1)
    assert hashlib.sha256(restored.encode("ascii")).hexdigest() == TEMPLATE_SHA256


def test_the_notice_names_a_year_and_a_licensor_and_no_placeholder_is_left():
    text = _text()
    assert "${" not in text
    match = NOTICE.match(_notice_lines(text)[0])
    assert match, _notice_lines(text)[0]
    year, licensor = match.groups()
    assert int(year[:4]) >= 2026
    assert licensor.strip() == licensor and len(licensor) >= 2


def test_the_package_metadata_names_the_license_the_file_holds():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["license"] == SPDX_ID
    # The id the build backend validates against the SPDX list (hatchling uses packaging).
    assert canonicalize_license_expression(project["license"]) == SPDX_ID
    assert project["license-files"] == ["LICENSE"]
    abbreviation = _text().split("## Abbreviation", 1)[1].split("##", 1)[0].strip()
    assert abbreviation == SPDX_ID
    # No trove classifier may contradict the expression (PEP 639 forbids both).
    assert not [c for c in project.get("classifiers", []) if c.startswith("License ::")]


def test_the_image_carries_the_license():
    assert re.search(r"^COPY .*\bLICENSE\b", (ROOT / "Dockerfile").read_text(), re.M)


def test_static_site_license_copy_and_font_license():
    site = ROOT / "site"
    if not site.exists():
        return
    for html in site.glob("*.html"):
        text = html.read_text(encoding="utf-8")
        assert not re.search(r"\bopen[- ]source\b|\bOSS\b", text, re.I), html.name
    src_font_lic = ROOT / "src" / "mayinsa" / "interfaces" / "web" / "fonts" / "LICENSE.txt"
    site_font_lic = site / "assets" / "fonts" / "LICENSE.txt"
    assert site_font_lic.read_bytes() == src_font_lic.read_bytes()
