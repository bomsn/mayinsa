from __future__ import annotations

import pytest

from mayinsa.core import app_names


@pytest.mark.parametrize("name, app", [
    ("Claude Code (work)", "claude-code"), ("claude-code/2.1.0 (cli)", "claude-code"),
    ("claude-code-laptop", "claude-code"), ("Claude", "claude"), ("claude-ai", "claude"),
    ("openai-mcp/1.0.0", "chatgpt"), ("ChatGPT", "chatgpt"), ("Google Antigravity", "antigravity"),
    ("Codex", "codex"), ("codexia", None), ("python-requests/2.3", None), ("", None), (None, None)])
def test_every_name_of_an_app_is_that_app(name, app):
    assert app_names.known(name) == app
    assert app_names.app_of(name) == (app or app_names._slug(name))


def test_a_handle_that_begins_like_an_app_stays_its_own():
    assert app_names.also_called("google-antigravity") == "antigravity"
    assert app_names.also_called("Claude Code") == "claude-code"
    assert app_names.also_called("claude-code-work") is None


def test_a_name_reads_as_one():
    assert [app_names.shown(n) for n in ("claude-code-laptop", "my_own-bot", "x" * 90)] == [
        "Claude Code", "My own bot", "X" + "x" * 59]


def test_every_app_that_is_known_has_a_name_to_show():
    assert {app for _starts, app in app_names._KNOWN} == set(app_names._SHOWN)
