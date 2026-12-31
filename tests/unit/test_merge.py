"""The merge decision is plain logic: no database, the same on every store."""

from __future__ import annotations

from mayinsa.core import merge
from mayinsa.core.trigram import similarity


class FakeLookups:
    def __init__(self, *, by_hash=None, by_ext=None, by_subject=None, candidates=()):
        self.by_hash, self.by_ext, self.by_subject = by_hash, by_ext, by_subject
        self.candidates = list(candidates)
        self.near_dup_called = False

    def live_id_by_hash(self, dedup_hash, *, exclude_id=None):
        return self.by_hash

    def live_id_by_external_id(self, project_id, type_id, external_id):
        return self.by_ext

    def key_holders(self, type_id, subject):
        return [{"id": self.by_subject, "niche": None}] if self.by_subject else []

    def near_dup_candidates(self, project_id, type_id, niche_id, content, limit):
        self.near_dup_called = True
        return self.candidates


def _write(**kw):
    base = dict(project_id="p", type_id="t", merge_mode="log", niche_id=None, niche=None,
                content="Ship the weekly benchmark report on Fridays.", subject=None,
                dedup_hash=b"h", is_keyed=False, external_id=None)
    return merge.Write(**{**base, **kw})


def _decide(write, look):
    return merge.decide(write, look, neardup_threshold=0.82)


def test_exact_duplicate_wins_over_everything():
    look = FakeLookups(by_hash="dup", by_ext="ext", by_subject="subj")
    assert _decide(_write(external_id="x", merge_mode="canonical", subject="s"), look) == merge.Dedup("dup")


def test_external_id_upserts_before_subject():
    look = FakeLookups(by_ext="ext", by_subject="subj")
    assert _decide(_write(external_id="x", merge_mode="canonical", subject="s"), look) == merge.Supersede("ext")


def test_canonical_subject_supersedes_and_never_trigram_checks():
    look = FakeLookups(by_subject="subj", candidates=[{"id": "x", "content": "anything"}])
    assert _decide(_write(merge_mode="canonical", subject="tone"), look) == merge.Supersede("subj")
    look = FakeLookups(candidates=[{"id": "x", "content": "Tone is calm."}])
    assert _decide(_write(merge_mode="canonical", subject="tone", content="Tone is calm."), look) == merge.Add()
    assert look.near_dup_called is False


def test_log_near_duplicate_dedups_at_threshold_only():
    text = "Ship the weekly benchmark report on Fridays."
    close = {"id": "close", "content": "Ship the weekly benchmark report on Friday."}
    far = {"id": "far", "content": "Interview three churned customers about pricing."}
    assert similarity(close["content"], text) >= 0.82 > similarity(far["content"], text)
    assert _decide(_write(content=text), FakeLookups(candidates=[far, close])) == merge.Dedup("close")
    assert _decide(_write(content=text), FakeLookups(candidates=[far])) == merge.Add()


def test_keyed_log_types_skip_trigram():
    look = FakeLookups(candidates=[{"id": "x", "content": "Ship the weekly benchmark report on Fridays."}])
    assert _decide(_write(is_keyed=True), look) == merge.Add()
    assert look.near_dup_called is False


def test_best_near_dup_prefers_highest_then_earliest():
    text = "Ship the weekly benchmark report on Fridays."
    a = {"id": "a", "content": text}
    b = {"id": "b", "content": text}
    assert merge.best_near_dup([a, b], text, 0.5) == ("a", 1.0)
    assert merge.best_near_dup([], text, 0.5) is None
