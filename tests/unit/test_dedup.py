"""Deterministic dedup helpers + canonical subject derivation."""

from __future__ import annotations

from mayinsa.core.dedup import compute_dedup_hash, derive_subject, normalize_for_hash


def test_normalize_for_hash_is_stable():
    assert normalize_for_hash("Hello,  World!") == normalize_for_hash("hello world")


def test_dedup_hash_same_content_same_scope_matches():
    a = compute_dedup_hash("p1", "t1", None, "The CTA links to /audit")
    b = compute_dedup_hash("p1", "t1", None, "the  cta links to /audit")
    assert a == b


def test_dedup_hash_differs_by_scope():
    a = compute_dedup_hash("p1", "t1", None, "same text")
    b = compute_dedup_hash("p1", "t2", None, "same text")
    c = compute_dedup_hash("p2", "t1", None, "same text")
    assert a != b and a != c


def test_derive_subject_canonical_from_keys():
    subj = derive_subject(["term"], {"term": "Citation Rate"}, "canonical", None)
    assert subj == "citation rate"


def test_derive_subject_explicit_wins():
    subj = derive_subject(["term"], {"term": "x"}, "canonical", "Explicit")
    assert subj == "explicit"


def test_derive_subject_has_no_key_without_one_from_the_caller():
    # A missing key must never fall back to a shared per-type key: every keyless write
    # would then replace the previous, unrelated one.
    assert derive_subject([], {}, "canonical", None) is None
    assert derive_subject(["topic"], {}, "canonical", None) is None
    assert derive_subject(["topic"], {"topic": "  "}, "canonical", None) is None
    assert derive_subject(["topic"], {}, "canonical", "   ") is None


def test_derive_subject_needs_every_key_part():
    keys = ["platform", "aspect"]
    assert derive_subject(keys, {"platform": "Reddit"}, "canonical", None) is None
    assert derive_subject(keys, {"platform": "Reddit", "aspect": "Tone"}, "canonical", None) == "reddit|tone"


def test_derive_subject_none_for_log():
    assert derive_subject(["term"], {"term": "x"}, "log", None) is None
