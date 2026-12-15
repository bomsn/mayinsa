"""End-to-end core behavior against a real Postgres: hygiene, dedup, supersession,
push shape, budget guarantee, on-query matches, and drift detection."""

from __future__ import annotations

from mayinsa.core import service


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


def test_find_claims_drift(project):
    service.log_entry(project=project, date="2026-05-10", platform="linkedin",
                      claim="A third of AI citations concentrate in a few domains", number="~33%")
    service.log_entry(project=project, date="2026-07-02", platform="reddit",
                      claim="38% of AI citations came from three domains", number="38%")
    res = service.find_claims(project, "AI citation concentration domains")
    assert res.returned >= 1
    assert all(c.status in ("active", "superseded") for c in res.claims)


def test_forget_soft(project):
    _setup_types(project)
    r = service.remember(project=project, niche="reddit", type="research-notes",
                        content="Ephemeral note to forget.")
    out = service.forget(r.id)
    assert out.get("forgotten") is True
    pack = service.context(project, niche="reddit", hint="ephemeral note")
    assert all(m.id != r.id for m in pack.matches)


def test_find_claims_matches_any_term_of_a_multi_word_topic(project):
    """Drift checks are asked in the agent's words, which rarely repeat every word of a
    prior claim. Requiring all of them (production: 'AI citations from Reddit' against
    ledger rows about 'ChatGPT answers' citing Reddit) found nothing at all."""
    service.log_entry(project=project, date="2026-08-20", platform="reddit",
                      claim="Reddit fell from 22.9% to 3.3% of ChatGPT answers", number="3.3%")
    service.log_entry(project=project, date="2026-07-02", platform="linkedin",
                      claim="Grouped 150k answers by the domains they cite", number="150k")
    res = service.find_claims(project, "AI citations from Reddit")
    assert any("22.9%" in c.claim for c in res.claims)
