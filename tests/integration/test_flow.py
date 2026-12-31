"""End-to-end core behavior against a real Postgres: hygiene, dedup, supersession,
push shape, budget guarantee, on-query matches, and drift detection."""

from __future__ import annotations

from mayinsa.core import service
from tests.ledger import post


def _setup_types(project: str) -> None:
    service.create_type(project, "brand-voice", surfacing_policy="always",
                        merge_mode="canonical", subject_keys=["aspect"], char_limit=400, priority=90)
    service.create_type(project, "content-ledger", surfacing_policy="digest",
                        merge_mode="log", digest_n=8, priority=60)
    service.create_type(project, "research-notes", surfacing_policy="on_query",
                        merge_mode="log", priority=40)
    service.create_niche(project, "reddit")


def test_remember_dedup_and_reject(project):
    _setup_types(project)
    r1 = service.remember(project=project, niche=None, type="brand-voice",
                          content="Voice is 'we', evidence-first, no hype.",
                          metadata={"aspect": "tone"})
    assert r1.status.value == "stored"

    r2 = service.remember(project=project, niche=None, type="brand-voice",
                          content="Voice is 'we', evidence-first, no hype.",
                          metadata={"aspect": "tone"})
    assert r2.status.value == "deduped"
    assert r2.id == r1.id

    rej = service.remember(project=project, niche=None, type="brand-voice",
                           content="Let me now set the tone to friendly.",
                           metadata={"aspect": "tone"})
    assert rej.status.value == "rejected"
    assert rej.reason


def test_canonical_supersession(project):
    _setup_types(project)
    a = service.remember(project=project, niche=None, type="brand-voice",
                         content="Tone is neutral.", metadata={"aspect": "tone"})
    b = service.remember(project=project, niche=None, type="brand-voice",
                         content="Tone is confident and evidence-first.", metadata={"aspect": "tone"})
    assert b.status.value == "updated"
    assert b.superseded_id == a.id

    pack = service.context(project)
    tones = [i for i in pack.pinned if i.type == "brand-voice"]
    assert len(tones) == 1
    assert "confident" in tones[0].text


def test_context_shape_and_matches(project):
    _setup_types(project)
    service.remember(project=project, niche=None, type="brand-voice",
                    content="Voice is 'we'.", metadata={"aspect": "voice"})
    service.remember(project=project, niche="reddit", type="research-notes",
                    content="Reddit removes first-comment links under 300 karma; lead with data.")

    # No hint -> matches empty, pinned present, catalog advertises types.
    pack = service.context(project)
    assert any(i.type == "brand-voice" for i in pack.pinned)
    assert pack.matches == []
    assert any(t.slug == "research-notes" for t in pack.catalog.types)

    # Hint -> on-query match surfaces without the agent knowing the type.
    hit = service.context(project, hint="reddit karma link placement")
    assert any("karma" in m.text for m in hit.matches)


def test_budget_never_drops_pinned(project):
    _setup_types(project)
    for i in range(4):
        service.remember(project=project, niche=None, type="brand-voice",
                        content=f"Rule number {i}: keep it evidence-first and concrete.",
                        metadata={"aspect": f"rule-{i}"})
    pack = service.context(project, budget_tokens=20)
    # rules in force never share the budget: a tiny one shows them all, cuts nothing
    assert len(pack.pinned) == 4
    assert pack.meta.truncated is False


def test_what_was_published_before_is_found_by_its_subject(project):
    earlier = [post(project, "2026-05-10", "linkedin",
                    "A third of AI citations concentrate in a few domains").item,
               post(project, "2026-07-02", "reddit",
                    "38% of AI citations came from three domains").item]
    found = service.search(project, "AI citation concentration domains", type="content-ledger")
    assert {e.item for e in found.entries} == set(earlier)


def test_forget_soft(project):
    _setup_types(project)
    r = service.remember(project=project, niche="reddit", type="research-notes",
                        content="Ephemeral note to forget.")
    out = service.forget(r.id)
    assert out.get("forgotten") is True
    pack = service.context(project, niche="reddit", hint="ephemeral note")
    assert all(m.id != r.id for m in pack.matches)


def test_a_search_matches_any_term_of_a_multi_word_topic(project):
    """Drift checks are asked in the agent's words, which rarely repeat every word of a
    prior claim, so one of them is enough."""
    post(project, "2026-08-20", "reddit", "Reddit bakers ask about gluten twice as often as last year")
    post(project, "2026-07-02", "linkedin", "Grouped 900 questions by the recipe they name")
    found = service.search(project, "gluten questions from Reddit", type="content-ledger")
    assert any("bakers" in e.summary for e in found.entries)
