"""`.env.example` tells the truth: what stands in it is read, what is read stands in it, and a value
behind a # is the one that holds without the line."""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path

from mayinsa.config import load_settings

ROOT = Path(__file__).resolve().parents[2]
LINE = re.compile(r"^(# )?([A-Z][A-Z0-9_]+)=(.*)$", re.M)
SAID = LINE.findall((ROOT / ".env.example").read_text(encoding="utf-8"))
COMPOSE = dict(re.findall(r"\$\{([A-Z_]+):-([^}]*)\}", (ROOT / "docker-compose.yml").read_text(encoding="utf-8")))
OF_A_LOCAL_CLIENT = {"CALL_LOG"}
# Handed from deploy.sh to the containers it starts, or said in .deploy.env.
OF_A_DEPLOY = {"IMAGE_BLUE", "IMAGE_GREEN", "IMAGE_WORKER", "START_WORKERS", "GREEN_PORT"}


def _read_by() -> str:
    files = [*(ROOT / "src").rglob("*.py"), *(ROOT / "deploy").glob("*.py"), *ROOT.glob("*/*.sh"),
             ROOT / "deploy.sh", ROOT / "docker-compose.yml"]
    return "\n".join(f.read_text(encoding="utf-8") for f in files)


def test_each_setting_stands_there_once_and_something_reads_it():
    names = [name for _, name, _ in SAID]
    assert len(names) == len(set(names))
    read = set(re.findall(r"[A-Z][A-Z0-9_]+", _read_by()))
    assert not set(names) - read


def test_each_setting_that_is_read_stands_there():
    asked = set(re.findall(r'r\.get\w*\("([A-Z_]+)"', (ROOT / "src/mayinsa/config.py").read_text(encoding="utf-8")))
    assert len(asked) > 40
    assert not (asked | set(COMPOSE)) - {name for _, name, _ in SAID} - OF_A_LOCAL_CLIENT - OF_A_DEPLOY


def test_an_example_says_what_holds_without_it(tmp_path, monkeypatch):
    for _, name, _ in SAID:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("JWT_SECRET", "the same twice")

    def with_file(text: str) -> dict:
        own = tmp_path / "own.env"
        own.write_text(text, encoding="utf-8")
        monkeypatch.setenv("ENV_FILE", str(own))
        return dataclasses.asdict(load_settings())

    examples = {name: value for behind, name, value in SAID if behind}
    in_docker = {name: value for name, value in examples.items() if name in COMPOSE}
    assert in_docker == {name: COMPOSE[name] for name in in_docker}
    given = {name: value for name, value in examples.items() if name not in in_docker}
    assert with_file("\n".join(f"{name}={value}" for name, value in given.items())) == with_file("")


def test_whatever_has_no_value_is_not_set(tmp_path, monkeypatch):
    """Docker hands an empty line to the app as an empty word."""
    for _, name, _ in SAID:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ENV_FILE", str(tmp_path / "none.env"))
    monkeypatch.setenv("JWT_SECRET", "the same twice")
    without = dataclasses.asdict(load_settings())
    for behind, name, value in SAID:
        if not behind and name != "JWT_SECRET":
            assert value == ""
            monkeypatch.setenv(name, "")
    assert dataclasses.asdict(load_settings()) == without
