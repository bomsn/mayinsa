"""Write-hygiene gate: rejects cruft/secrets/over-long/questions; accepts clean facts."""

from __future__ import annotations

import pytest

from mayinsa.core.errors import Rejected
from mayinsa.core.hygiene import lint, normalize


def _lint(text, char_limit=None, allow_sensitive=False):
    lint(normalize(text), char_limit=char_limit, max_chars=2000, allow_sensitive=allow_sensitive)


def test_normalize_strips_comments_and_whitespace():
    assert normalize("Voice   is  we.  <!-- note -->") == "Voice is we."


def test_accepts_clean_declarative_fact():  # allow-smoke: must not raise
    _lint("Voice is first-person plural ('we'); evidence-first; no hype adjectives.")


@pytest.mark.parametrize(
    "text",
    [
        "Let me now add the brand voice rules.",
        "As we discussed, the CTA should link to /audit.",
        "I'll update the positioning to focus on evidence.",
        "Great question — the voice is 'we'.",
        "In this session we decided to use evidence-first tone.",
    ],
)
def test_rejects_conversational_cruft(text):
    with pytest.raises(Rejected):
        _lint(text)


def test_rejects_secret_by_default():
    with pytest.raises(Rejected):
        _lint("deploy key api_key: sk-abcdefghijklmnopqrstuvwxyz12")


def test_allow_sensitive_overrides_secret():  # allow-smoke: must not raise
    _lint("api_key: sk-abcdefghijklmnopqrstuvwxyz12", allow_sensitive=True)


def test_rejects_over_length():
    with pytest.raises(Rejected):
        _lint("x" * 300, char_limit=240)


def test_rejects_bare_question():
    with pytest.raises(Rejected):
        _lint("What is our brand voice?")


def test_rejects_empty_after_normalization():
    with pytest.raises(Rejected):
        _lint("   <!-- only a comment -->   ")
