"""The image installs with constraints.txt, so it must describe the environment the tests
actually ran in: a dependency upgraded without regenerating it would ship versions no
test ever saw (scripts/freeze_constraints.py regenerates it)."""

from __future__ import annotations

import importlib.metadata
from pathlib import Path

CONSTRAINTS = Path(__file__).resolve().parents[2] / "constraints.txt"


def test_every_installed_package_matches_its_pin():
    pins = dict(line.split(";", 1)[0].strip().split("==", 1)  # a platform marker aside
                for line in CONSTRAINTS.read_text(encoding="utf-8").splitlines()
                if "==" in line and not line.startswith("#"))
    stale = {}
    for name, pinned in pins.items():
        try:
            installed = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            continue  # pinned for another platform or an optional extra
        if installed != pinned:
            stale[name] = (pinned, installed)
    assert stale == {}, f"constraints.txt is stale (pinned, installed): {stale}"
    assert "mcp" in pins and "fastapi" in pins  # the runtime set is actually in there


def test_the_image_base_is_pinned_by_digest():
    """A tag moves (python:3.12-slim went from Debian 12 to 13): the image's OS and its
    SQLite must be the ones tested until someone bumps the digest on purpose."""
    dockerfile = CONSTRAINTS.with_name("Dockerfile").read_text(encoding="utf-8")
    bases = [line.split()[1] for line in dockerfile.splitlines() if line.startswith("FROM ")]
    assert bases and all("@sha256:" in b for b in bases), bases
