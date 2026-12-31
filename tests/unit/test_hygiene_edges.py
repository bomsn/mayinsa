"""What a memory's text, keys and numbers may be."""

from __future__ import annotations

import pytest

from mayinsa.core.errors import Rejected
from mayinsa.core.hygiene import lint, normalize


def _lint(text, allow_meta=False, allow_sensitive=False):
    lint(normalize(text), char_limit=None, max_chars=2000,
         allow_sensitive=allow_sensitive, allow_meta=allow_meta)


@pytest.mark.parametrize(
    "text",
    [
        "The CTA button copy is 'Let me see my report'.",
        "Users frequently say 'let me think about it' before churning.",
        "Support macro: 'Great question - here is how billing works.'",
    ],
)
def test_quoted_phrases_are_not_false_positives(text):  # allow-smoke: must not raise
    # Anchored patterns only catch LEADING chatter, not mid-sentence quotes.
    _lint(text)


@pytest.mark.parametrize(
    "text",
    ["Let me now set the tone.", "Great question, the voice is 'we'."],
)
def test_leading_chatter_still_rejected(text):
    with pytest.raises(Rejected):
        _lint(text)


def test_allow_meta_overrides_phrase_lint():  # allow-smoke: must not raise
    _lint("Let me now set the tone.", allow_meta=True)  # explicit override


def test_allow_meta_does_not_bypass_secrets():
    with pytest.raises(Rejected):
        _lint("api_key: sk-abcdefghijklmnopqrstuvwxyz12", allow_meta=True)


@pytest.mark.parametrize(
    "secret",
    [
        "connection is postgresql://user:secretpw@db.internal:5432/prod",
        "token eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcDEF123",
        "hash 0123456789abcdef0123456789abcdef01234567",
    ],
)
def test_secret_shapes_are_refused(secret):
    with pytest.raises(Rejected):
        _lint(secret)


@pytest.mark.parametrize(
    "text",
    [
        "It works better than the alternative.",         # bare 'it' subject
        "This is the approach we should take.",          # bare 'this'
        "As requested, the CTA links to /audit.",        # request reference
        "The above shows a 40% lift.",                   # back-reference
        "They were the top performers earlier in the chat.",
    ],
)
def test_rejects_chat_context_dependent(text):
    # Must be self-contained: a fresh session with no chat history has to understand it.
    with pytest.raises(Rejected):
        _lint(text)


@pytest.mark.parametrize(
    "text",
    [
        "This CTA button converts 40% better than the question variant.",  # 'this <noun>' ok
        "It takes three retries before the API call succeeds.",            # expletive 'it takes' not flagged
        "Reddit removes first-comment links under 300 karma.",
    ],
)
def test_accepts_self_contained_facts(text):  # allow-smoke: must not raise
    _lint(text)  # should not raise
