"""Regression tests for the production-hardening fixes (concurrency, typo guard,
structured ledger dedup, metadata cap, hard-delete audit)."""

from __future__ import annotations

import threading
import uuid

import pytest

from mayinsa.core import service
from mayinsa.core.errors import InvalidInput, NotFound
from tests.sql import fetch_one, tx


def test_concurrent_identical_remember_no_errors(project):
    service.create_type(project, "notes", surfacing_policy="on_query", merge_mode="log")
    results, errors = [], []

    def worker():
        try:
            results.append(service.remember(
                project=project, niche=None, type="notes",
                content="Concurrent identical probe entry.").status.value)
        except Exception as e:  # noqa: BLE001
            errors.append(repr(e))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]

    assert errors == []                       # no raw 500s
    assert results.count("stored") == 1       # exactly one winner
    assert results.count("deduped") == 7      # the rest dedup cleanly


def test_concurrent_canonical_supersession_no_errors(project):
    service.create_type(project, "voice", surfacing_policy="always", merge_mode="canonical",
                        subject_keys=["aspect"])
    errors = []

    def worker(i):
        try:
            service.remember(project=project, niche=None, type="voice",
                             content=f"Tone variant {i}.", metadata={"aspect": "tone"})
        except Exception as e:  # noqa: BLE001
            errors.append(repr(e))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]

    assert errors == []
    # exactly one live canonical remains for the subject
    row = fetch_one(
        "SELECT count(*) AS n FROM fg_memories m JOIN fg_types t ON t.id = m.type_id "
        "JOIN fg_projects p ON p.id = m.project_id "
        "WHERE p.slug = %s AND t.slug = 'voice' AND m.subject = 'tone' AND m.expired_at IS NULL",
        (project,),
    )
    assert row["n"] == 1


def test_typo_guard_requires_existing_type(project):
    service.create_type(project, "brand-voice", surfacing_policy="always", merge_mode="canonical")
    with pytest.raises(NotFound):
        service.remember(project=project, niche=None, type="brand-vioce", content="typo.")
    # explicit opt-in still works
    r = service.remember(project=project, niche=None, type="new-type",
                         content="Intentional new type.", create_missing=True)
    assert r.status.value == "stored"


def test_typo_guard_requires_existing_niche(project):
    service.create_type(project, "notes", surfacing_policy="on_query", merge_mode="log")
    service.create_niche(project, "gtm/reddit")
    with pytest.raises(NotFound, match="gtm/reddit"):  # names the close match
        service.remember(project=project, niche="gtm/redit", type="notes", content="typo.")
    assert "gtm/redit" not in {n["slug"] for n in service.list_niches(project)}
    r = service.remember(project=project, niche="gtm/blog", type="notes",
                         content="Intentional new niche.", create_missing=True)
    assert r.status.value == "stored"


def test_a_new_name_is_bounded_and_an_existing_one_keeps_working(project):
    """A name becomes a path in the Markdown export (Windows refuses 260 characters), so a
    new one is capped per '/' part; one that already exists (an older build, an import)
    is still found and written to."""
    from mayinsa.core.taxonomy import MAX_NAME_CHARS

    # unique per run: a project this test failed to refuse once must not exist the next time
    long = (uuid.uuid4().hex * 3)[:MAX_NAME_CHARS + 1]
    for call in (lambda: service.create_project(long),
                 lambda: service.create_type(project, long, kind="note"),
                 lambda: service.create_niche(project, f"gtm/{long}"),
                 lambda: service.remember(project=project, niche=None, type=long,
                                          content="A note to a type that is too long.",
                                          create_missing=True)):
        with pytest.raises(InvalidInput, match=f"at most {MAX_NAME_CHARS} characters"):
            call()
    service.create_niche(project, "gtm/" + "y" * MAX_NAME_CHARS)  # at the bound: fine
    with tx() as cur:  # as an older build may have stored one
        cur.execute("INSERT INTO fg_niches (id, project_id, slug) SELECT %s, id, %s FROM "
                    "fg_projects WHERE slug = %s", (str(uuid.uuid4()), long, project))
    r = service.remember(project=project, niche=long, type="idea",
                         content="Written to a long niche an older build made.")
    assert r.status.value == "stored", r.reason


def test_unknown_niche_never_widens_scope(project):
    service.create_type(project, "notes", surfacing_policy="on_query", merge_mode="log")
    service.remember(project=project, niche=None, type="notes", content="Project-wide note.")
    with pytest.raises(NotFound):
        service.recall(project, niche="nope")
    pack = service.context(project, niche="nope")
    assert any("'nope' does not exist" in h for h in pack.catalog.hints)


def test_update_rekeys_canonical_subject_and_keeps_source(project):
    service.create_type(project, "voice", surfacing_policy="always", merge_mode="canonical",
                        subject_keys=["aspect"])
    a = service.remember(project=project, niche=None, type="voice", content="Tone is calm.",
                         metadata={"aspect": "tone"}, source="mcp")
    b = service.update(a.id, metadata={"aspect": "pace"})
    row = fetch_one("SELECT subject, source FROM fg_memories WHERE id = %s", (b.id,))
    assert row["subject"] == "pace" and row["source"] == "mcp"
    # the old key is free again: a new 'tone' write stores instead of superseding 'pace'
    c = service.remember(project=project, niche=None, type="voice", content="Tone is warm.",
                         metadata={"aspect": "tone"})
    assert c.status.value == "stored"
    # re-keying onto a subject another live row holds is refused, not silently merged
    with pytest.raises(InvalidInput):
        service.update(c.id, metadata={"aspect": "pace"})


def test_unknown_project_guarded(project):
    with pytest.raises(NotFound):
        service.remember(project="definitely-not-a-project", niche=None, type="x", content="y")


def test_ledger_structured_dedup_respects_date(project):
    a = service.log_entry(project=project, date="2026-07-01", platform="reddit",
                          claim="same claim text", number="38%")
    b = service.log_entry(project=project, date="2026-07-08", platform="reddit",
                          claim="same claim text", number="38%")  # new date -> new entry
    c = service.log_entry(project=project, date="2026-07-01", platform="reddit",
                          claim="same claim text", number="38%")  # exact repeat -> dedupe
    assert a.status.value == "stored"
    assert b.status.value == "stored"
    assert c.status.value == "deduped"


def test_metadata_size_cap(project):
    service.create_type(project, "notes", surfacing_policy="on_query", merge_mode="log")
    big = {"blob": "x" * 20000}
    r = service.remember(project=project, niche=None, type="notes", content="ok", metadata=big)
    assert r.status.value == "rejected"
    assert "metadata too large" in (r.reason or "")


def test_hard_delete_writes_audit_row(project):
    service.create_type(project, "notes", surfacing_policy="on_query", merge_mode="log")
    r = service.remember(project=project, niche=None, type="notes", content="to be purged")
    service.forget(r.id, force=True, actor="test")
    row = fetch_one(
        "SELECT action, actor FROM fg_audit_log WHERE memory_id = %s AND action = 'delete'",
        (r.id,),
    )
    assert row is not None and row["actor"] == "test"
    # the memory itself is gone
    gone = fetch_one("SELECT id FROM fg_memories WHERE id = %s", (r.id,))
    assert gone is None


def test_hierarchical_niche_inheritance_and_drilldown(project):
    service.create_type(project, "brand-voice", surfacing_policy="always",
                        merge_mode="canonical", subject_keys=["aspect"])
    service.create_type(project, "content-ledger", surfacing_policy="digest", merge_mode="log")
    # project-wide pin + two nested niche writes
    service.remember(project=project, niche=None, type="brand-voice",
                     content="Voice is 'we', evidence-first.", metadata={"aspect": "tone"})
    service.log_entry(project=project, date="2026-07-01", platform="reddit", claim="reddit claim")
    service.log_entry(project=project, date="2026-07-02", platform="linkedin", claim="linkedin claim")

    # project level advertises the gtm area
    top = service.context(project)
    assert "gtm" in [n.slug for n in top.catalog.niches]

    # gtm advertises its children
    area = service.context(project, niche="gtm")
    kids = {n.slug for n in area.catalog.niches}
    assert {"gtm/reddit", "gtm/linkedin"} <= kids

    # drilling into gtm/reddit inherits the project-wide pin and shows only reddit's ledger
    leaf = service.context(project, niche="gtm/reddit")
    assert any(i.type == "brand-voice" for i in leaf.pinned)      # inherited from project
    ledger = [d for d in leaf.digests if d.type == "content-ledger"]
    assert ledger and ledger[0].total == 1
    assert "reddit" in ledger[0].items[0].text and "linkedin" not in ledger[0].items[0].text


def test_global_preferences_surface_in_every_project(project):
    # global project + its types are seeded by migration 0006
    pref = service.remember(project="global", niche=None, type="preference",
                            content="Prefer evidence-first writing; ask before publishing.",
                            metadata={"aspect": "house-style"})
    pat = service.remember(project="global", niche=None, type="pattern",
                           content="Stat-led hooks outperform question hooks across channels.")
    try:
        # a preference shows up in an unrelated project's pinned, tagged niche='global'
        pack = service.context(project)
        assert any(i.niche == "global" and "evidence-first" in i.text for i in pack.pinned)
        # a global pattern surfaces on a matching hint
        hit = service.context(project, hint="which hook format performs best")
        assert any(m.niche == "global" and "Stat-led" in m.text for m in hit.matches)
    finally:
        # Remove only the rows this test wrote: `global` is shared by every project, and
        # a scope-wide DELETE here once wiped real preferences on a non-test database.
        from tests.sql import tx
        with tx() as cur:
            cur.execute("DELETE FROM fg_memories WHERE id = ANY(%s::uuid[])",
                        ([r.id for r in (pref, pat) if r.id],))


def test_catalog_types_carry_descriptions(project):
    service.create_type(project, "notes", surfacing_policy="on_query", merge_mode="log",
                        description="Long-tail research.")
    pack = service.context(project)
    notes = [t for t in pack.catalog.types if t.slug == "notes"]
    assert notes and notes[0].description == "Long-tail research."


def test_budget_zero_is_explicit_not_default(project):
    """budget=0 is a request for the rules alone (they never share the budget), not
    "unset": records that the default budget would show are left out."""
    service.create_type(project, "bv", surfacing_policy="always", merge_mode="canonical",
                        subject_keys=["a"])
    service.create_type(project, "log", kind="record")
    service.remember(project=project, niche=None, type="bv", content="A pin.", metadata={"a": "x"})
    service.remember(project=project, niche=None, type="log", content="Shipped the teardown.")
    assert service.context(project).digests  # the default budget shows the record
    pack = service.context(project, budget_tokens=0)
    assert [i.text for i in pack.pinned] == ["A pin."] and pack.digests == []
    assert pack.meta.budget_tokens == 0 and pack.meta.truncated is True
    with pytest.raises(InvalidInput, match="budget must be"):
        service.context(project, budget_tokens=-1)


def test_update_never_rekeys_an_explicit_subject(project):
    """A subject chosen explicitly at write time is the caller's key: editing unrelated
    metadata must not silently re-key it from subject_keys."""
    service.create_type(project, "voice", surfacing_policy="always", merge_mode="canonical",
                        subject_keys=["platform"])
    a = service.remember(project=project, niche=None, type="voice", content="Reddit voice is dry.",
                         metadata={"platform": "reddit"}, subject="reddit-voice")
    b = service.update(a.id, metadata={"note": "checked"})
    assert fetch_one("SELECT subject FROM fg_memories WHERE id = %s", (b.id,))["subject"] == "reddit-voice"
    # a later write for the explicit key still supersedes it (one live value)
    c = service.remember(project=project, niche=None, type="voice", content="Reddit voice is wry.",
                         metadata={"platform": "reddit"}, subject="reddit-voice")
    assert c.status.value == "updated" and c.superseded_id == b.id


def test_update_gives_a_keyless_rule_its_key(project):
    """A rule saved without its key is its own entry until it gets one; the key can be
    given directly (the dashboard's Key field), not only through the type's metadata."""
    service.create_type(project, "hard-decisions", surfacing_policy="always",
                        merge_mode="canonical", subject_keys=["topic"])
    service.create_type(project, "notes", surfacing_policy="on_query", merge_mode="log")
    bare = service.remember(project=project, niche=None, type="hard-decisions",
                            content="Video creative territory is loss aversion.")
    other = service.remember(project=project, niche=None, type="hard-decisions",
                             content="Pricing pages show yearly first.", subject="pricing")
    keyed = service.update(bare.item, project=project, subject="  Video Territory ")
    assert keyed.status.value == "updated"
    assert fetch_one("SELECT subject FROM fg_memories WHERE id = %s",
                     (keyed.id,))["subject"] == "video territory"
    # now a keyed correction replaces it
    fixed = service.remember(project=project, niche=None, type="hard-decisions",
                             content="Video creative territory is loss aversion, stated plainly.",
                             subject="video territory")
    assert fixed.status.value == "updated" and fixed.superseded_id == keyed.id
    # the same key again changes nothing; another item's key is refused
    same = service.update(fixed.item, project=project, subject="VIDEO TERRITORY")
    assert same.status.value == "deduped"
    with pytest.raises(InvalidInput, match=f"{other.item} already holds subject 'pricing'"):
        service.update(fixed.item, project=project, subject="pricing")
    # an agent can't re-key a rule the user set
    refused = service.update(other.item, project=project, subject="pricing page", origin="agent")
    assert refused.status.value == "rejected" and "a rule the user set" in refused.reason
    # "" is what clients send for "not given": the key stays, and so does the item
    kept = service.update(fixed.item, project=project, subject="")
    assert kept.status.value == "deduped"
    # a proposal put in force takes the key of the rule it replaces: a key sent along is
    # refused for that reason (not as a clash with that rule's key)
    proposal = service.remember(project=project, niche=None, type="hard-decisions",
                                content="Pricing pages show monthly first.",
                                subject="pricing", origin="agent")
    with pytest.raises(InvalidInput, match="takes its key"):
        service.update(proposal.item, project=project, status="active", subject="pricing")
    # a type that keeps no key refuses one, and merging takes no other change
    note = service.remember(project=project, niche=None, type="notes", content="A loose note.")
    with pytest.raises(InvalidInput, match="keeps no key"):
        service.update(note.item, project=project, subject="x")
    with pytest.raises(InvalidInput, match="send other changes separately"):
        service.update(note.item, project=project, subject="x", merged_into=bare.item)


def test_keyless_rules_never_replace_each_other(project):
    """Production lost live decisions this way: keyed rule types written without their
    key all shared one hidden subject, so each write replaced an unrelated rule."""
    service.create_type(project, "hard-decisions", surfacing_policy="always",
                        merge_mode="canonical", subject_keys=["topic"])
    blocked = service.remember(project=project, niche=None, type="hard-decisions",
                               content="The secondary Reddit account is blocked; route its work elsewhere.")
    video = service.remember(project=project, niche=None, type="hard-decisions",
                             content="Video creative territory is loss aversion, not invisibility.")
    assert blocked.status.value == video.status.value == "stored"
    assert "keyed by metadata.topic" in (video.note or "")
    pinned = {i.text for i in service.context(project).pinned}
    assert {"The secondary Reddit account is blocked; route its work elsewhere.",
            "Video creative territory is loss aversion, not invisibility."} <= pinned

    # Adding the key later makes it a keyed rule, and a keyed correction replaces it.
    keyed = service.update(video.id, metadata={"topic": "video territory"})
    fixed = service.remember(project=project, niche=None, type="hard-decisions",
                             content="Video creative territory is loss aversion, stated plainly.",
                             metadata={"topic": "video territory"})
    assert fixed.status.value == "updated" and fixed.superseded_id == keyed.id
    # keyed now, so no keyless note; only the advice to add the reason (it has no body)
    assert [n.code for n in fixed.notes] == ["no_reason"]
    pinned = {i.text for i in service.context(project).pinned}
    assert "The secondary Reddit account is blocked; route its work elsewhere." in pinned


def test_missing_niche_hint_names_the_parent_it_falls_back_to(project):
    service.create_niche(project, "gtm")
    pack = service.context(project, niche="gtm/redit")
    assert any("nearest existing parent 'gtm'" in h for h in pack.catalog.hints)


def test_concurrent_write_during_update_is_a_conflict_not_a_500(project, monkeypatch):
    """A uniqueness race inside update() surfaces as a typed Conflict (HTTP 409), not a
    raw driver error."""
    from mayinsa.core import memories
    from mayinsa.core.errors import Conflict
    from tests.sql import unique_violation

    service.create_type(project, "notes", surfacing_policy="on_query", merge_mode="log")
    r = service.remember(project=project, niche=None, type="notes", content="Conflict probe.")

    def racing(*a, **kw):
        raise unique_violation()

    monkeypatch.setattr(memories, "_update_once", racing)
    with pytest.raises(Conflict):
        service.update(r.id, content="Conflict probe, edited.")
