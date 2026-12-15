"""Unit tests for hosted per-agent keys: key format, secret hygiene, default-project
scoping, and cross-project default-niche isolation. DB-free and ML-free."""

from __future__ import annotations

import pytest

from mayinsa import identity, names
from mayinsa.core import hygiene, refs, taxonomy
from mayinsa.core.errors import Rejected


def test_hygiene_rejects_mayinsa_agent_key_in_content_and_body():
    """A raw Mayinsa per-agent key must be refused by write hygiene unless allow_sensitive."""
    fake_key = f"{names.APP}_ak_" + "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-ab"
    with pytest.raises(Rejected, match="secret/credential"):
        hygiene.lint(f"Use token {fake_key} for support-bot.", char_limit=None,
                     max_chars=2000, allow_sensitive=False)
    with pytest.raises(Rejected, match="secret/credential"):
        hygiene.clean_body(f"Authorization: Bearer {fake_key}", max_chars=16000,
                           allow_sensitive=False)
    # A key ending with '-' followed by whitespace/EOF must also be caught.
    hyphen_end = f"{names.APP}_ak_" + "A" * 31 + "-"
    with pytest.raises(Rejected, match="secret/credential"):
        hygiene.lint(f"Token {hyphen_end} leaked.", char_limit=None,
                     max_chars=2000, allow_sensitive=False)
    # Explicit override still works for intentional documentation.
    hygiene.lint(f"Example format {fake_key} for docs.", char_limit=None,
                 max_chars=2000, allow_sensitive=True)


def test_apply_default_project_scopes_only_bare_item_refs():
    """A key's default_project frames bare #n refs, never narrowing UUIDs or qualified refs."""
    uid = "550e8400-e29b-41d4-a716-446655440000"
    assert refs.apply_default_project(None, "acme", ["#12"]) == ("acme", ["#12"])
    assert refs.apply_default_project(None, "acme", [uid]) == (None, [uid])
    assert refs.apply_default_project(None, "acme", ["global#3"]) == (None, ["global#3"])
    assert refs.apply_default_project(None, "acme", ["#4", uid, "global#2"]) == (
        None, ["acme#4", uid, "global#2"],
    )
    # Empty / None-only ref lists must not gain a project frame via vacuously-true all([]).
    assert refs.apply_default_project(None, "acme", []) == (None, [])
    assert refs.apply_default_project(None, "acme", [None, ""]) == (None, [None, ""])
    # Huge numeric refs (>4300 digits) must never crash Python's int-string limit.
    huge = "#" + "9" * 5000
    assert refs.apply_default_project(None, "acme", [huge, "global#1"]) == (
        None, [f"acme{huge}", "global#1"],
    )
    # Explicit project always wins.
    assert refs.apply_default_project("other", "acme", ["#12"]) == ("other", ["#12"])
    assert refs.apply_default_project(None, None, ["#12"]) == (None, ["#12"])


def test_caller_default_niche_respects_default_project_boundary():
    """When a key pins both default_project and default_niche, the department applies to
    that project only and never leaks into another project or global."""
    with identity.acting_as(identity.Caller(
        actor="agent-key:1", agent="support-bot", default_project="acme", default_niche="support",
    )):
        assert taxonomy.caller_default_niche("acme") == "support"
        assert taxonomy.caller_default_niche("other") is None
        assert taxonomy.caller_default_niche("global") is None

    # Without default_project (local --niche or project-agnostic key), applies on non-global.
    with identity.acting_as(identity.Caller(
        actor="local", agent="support-bot", default_niche="support",
    )):
        assert taxonomy.caller_default_niche("acme") == "support"
        assert taxonomy.caller_default_niche("other") == "support"
        assert taxonomy.caller_default_niche("global") is None
