"""Which app a name belongs to. One app comes under several: what it registers when it signs in
("Claude Code (work)"), the key somebody made for it ("claude-code-laptop"), the program that calls
("claude-code/2.1"). It is one app all the same, however often it was connected."""

from __future__ import annotations

import re

# How the names of an app begin. The longer of two that share a beginning comes first.
_KNOWN = (("claude-code", "claude-code"), ("claude", "claude"), ("codex", "codex"),
          ("chatgpt", "chatgpt"), ("openai", "chatgpt"), ("google-antigravity", "antigravity"),
          ("antigravity", "antigravity"), ("gemini", "gemini"), ("grok", "grok"), ("xai", "grok"),
          ("cursor", "cursor"), ("visual-studio-code", "vscode"), ("vscode", "vscode"),
          ("windsurf", "windsurf"), ("perplexity", "perplexity"), ("le-chat", "mistral"),
          ("mistral", "mistral"))

_SHOWN = {"claude-code": "Claude Code", "claude": "Claude", "codex": "Codex", "chatgpt": "ChatGPT",
          "antigravity": "Antigravity", "gemini": "Gemini", "grok": "Grok", "cursor": "Cursor",
          "vscode": "VS Code", "windsurf": "Windsurf", "perplexity": "Perplexity",
          "mistral": "Le Chat"}
_MOST_SHOWN = 60


def _slug(name: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")


def known(name: str | None) -> str | None:
    slug = _slug(name)
    return next((app for starts, app in _KNOWN
                 if slug == starts or slug.startswith(f"{starts}-")), None)


def also_called(name: str) -> str | None:
    """The app this very name stands for. A handle that only begins like it ("claude-code-work") is
    an agent of its own."""
    return dict(_KNOWN).get(_slug(name))


def shown(name: str) -> str:
    """For a person to read."""
    app = known(name)
    plain = " ".join(name.replace("-", " ").replace("_", " ").split())[:_MOST_SHOWN]
    return _SHOWN[app] if app else plain[:1].upper() + plain[1:]


def app_of(name: str | None) -> str:
    """The same for every name of one app; an app nobody here knows is its own whole name. Empty:
    it gave none."""
    return known(name) or _slug(name)
