"""Dedup must never lose what was said: no entry overwritten by one about something else,
no new wording dropped as a "duplicate", and no input that crashes instead of refusing.
Each case here was a real way to lose data or fail with a 500."""

from __future__ import annotations

from mayinsa.core import merge, service


def _ledger(p, date, content, **meta):
    return service.remember(project=p, niche=None, type="content-ledger", content=content,
                            metadata={"date": date, "platform": "reddit", **meta})


def test_claimless_posts_on_different_days_are_different_entries(project):
    service.create_type(project, "content-ledger", kind="record",
                        content_schema={"dedup_keys": ["date", "platform", "claim"]})
    line = "reddit lever=comment topic=pricing thread"
    a = _ledger(project, "2026-10-01", f"2026-10-01 {line}")
    b = _ledger(project, "2026-10-08", f"2026-10-08 {line}")
    c = _ledger(project, "2026-10-15", f"2026-10-15 {line} again")
    assert [r.status.value for r in (a, b, c)] == ["stored", "stored", "stored"]
    assert len({a.item, b.item, c.item}) == 3
    # a true replay of one of them is still one entry
    assert _ledger(project, "2026-10-08", f"2026-10-08 {line}").item == b.item
    # the same text on another day is another post, even with no figure to tell them apart
    plain = "reddit lever=comment topic=weekly pricing thread"
    e = _ledger(project, "2026-11-01", plain)
    f = _ledger(project, "2026-11-08", plain)
    assert (e.status.value, f.status.value) == ("stored", "stored") and e.item != f.item
    # and two different claimless posts on one day stay two
    d = _ledger(project, "2026-10-08", "2026-10-08 reddit lever=post topic=launch week recap")
    assert d.status.value == "stored" and d.item != b.item


def test_a_null_key_is_no_key(project):
    service.create_type(project, "preference", kind="rule", subject_keys=["aspect"])
    a = service.remember(project=project, niche=None, type="preference", metadata={"aspect": None},
                         content="Prefer plain words in every client message.")
    b = service.remember(project=project, niche=None, type="preference", metadata={"aspect": None},
                         content="Prefer ISO dates in every written record.")
    assert (a.status.value, b.status.value) == ("stored", "stored") and a.item != b.item
    assert "keyed by metadata.aspect" in (b.note or "")


def test_a_matched_entry_with_new_wording_keeps_the_new_wording(project):
    service.create_type(project, "content-ledger", kind="record",
                        content_schema={"dedup_keys": ["date", "platform", "claim"]})
    first = _ledger(project, "2026-10-01", "2026-10-01 reddit claim=X -> 40 upvotes after 6h", claim="X")
    later = _ledger(project, "2026-10-01", "2026-10-01 reddit claim=X -> 212 upvotes, 31 comments after 48h",
                    claim="X")
    assert later.status.value == "updated" and later.item == first.item
    got = service.get_items([first.item], project=project).items[0]
    assert got.summary.endswith("212 upvotes, 31 comments after 48h")
    # text that normalizes the same but flips a sign is a new wording too, not a duplicate
    service.create_type(project, "notes", kind="note")
    up = service.remember(project=project, niche=None, type="notes", content="Signups changed +12% this week.")
    down = service.remember(project=project, niche=None, type="notes", content="Signups changed -12% this week.")
    assert down.status.value in ("updated", "stored") and down.status.value != "deduped"
    assert service.get_items([down.item], project=project).items[0].summary == "Signups changed -12% this week."
    assert up.item == down.item or down.status.value == "stored"


def test_the_same_text_in_another_niche_is_pointed_out(project):
    service.create_type(project, "research", kind="note")
    for path in ("blog", "docs"):
        service.create_niche(project, path)
    text = "Comparison pages are the surface AI cites us on most often."
    first = service.remember(project=project, niche="blog", type="research", content=text)
    again = service.remember(project=project, niche="docs", type="research", content=text)
    assert again.status.value == "stored" and [s.item for s in again.similar] == [first.item]


def test_figures_written_differently_are_the_same_figures():
    assert merge.same_figures("1,000 visits", "1000 visits")
    assert merge.same_figures("ROI 3.0", "ROI 3")
    assert not merge.same_figures("ROI 3.5", "ROI 3")
    assert not merge.same_figures("changed +12%", "changed -12%")
    assert not merge.same_figures("> 40%", "< 40%")


def test_input_the_database_cannot_hold_is_refused_never_a_crash(project):
    service.create_type(project, "notes", kind="note")
    service.remember(project=project, niche=None, type="notes", content="Zebrafin pricing pilot notes.")
    assert service.search(project, "zebra\x00fin pricing").returned >= 0
    assert service.context(project, hint="pricing\x00").scope.project == project
    assert service.find_claims(project, "pricing\x00pilot").project == project
    assert service.recall(project, query="pri\x00cing").returned >= 0
    deep: dict = {}
    node = deep
    for _ in range(900):
        node["x"] = {}
        node = node["x"]
    r = service.remember(project=project, niche=None, type="notes", metadata=deep,
                         content="A note with absurdly nested metadata.")
    assert r.status.value == "rejected" and "nested more than" in r.reason


def test_a_flood_of_proposals_is_counted_not_listed(project):
    service.create_type(project, "rule", kind="rule", subject_keys=["topic"])
    for i in range(30):
        service.remember(project=project, niche=None, type="rule", origin="agent",
                         content=f"Proposal number {i} about a distinct subject {i * 7919}.",
                         metadata={"topic": f"t{i}"})
    hint = next(h for h in service.context(project).catalog.hints if "proposed rule(s)" in h)
    assert hint.startswith("30 proposed rule(s)") and "and 10 more" in hint
