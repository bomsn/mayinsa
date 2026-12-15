"""Every item an agent is shown carries its stable reference, and a reference to an item
of another project (a global preference merged into a pack) can never land on the
current project's item with the same number.

Expected numbers come from the stored rows (SQL), never from the read under test.
"""

from __future__ import annotations

import pytest

from mayinsa.core import service
from mayinsa.core.errors import InvalidInput, NotFound
from tests.sql import fetch_all, fetch_one, tx
from tests.scenarios.generators import ideas, notes


def _item_no(memory_id: str) -> int:
    return fetch_one("SELECT item_no FROM fg_memories WHERE id = %s", (memory_id,))["item_no"]


def _versions(project: str, item_no: int) -> list[dict]:
    return fetch_all(
        "SELECT m.content, m.expired_at IS NULL AS live FROM fg_memories m "
        "JOIN fg_projects p ON p.id = m.project_id WHERE p.slug = %s AND m.item_no = %s "
        "ORDER BY m.recorded_at, m.id", (project, item_no))


@pytest.fixture()
def shaped(project):
    service.create_type(project, "rule", kind="rule", subject_keys=["topic"])
    service.create_type(project, "log", kind="record")
    service.create_type(project, "idea", kind="item")
    service.create_type(project, "runbook", kind="pointer")
    service.create_niche(project, "gtm/reddit")
    return project


def test_every_pack_section_names_each_item(shaped, global_items):
    p = shaped
    rule = service.remember(project=p, niche=None, type="rule", metadata={"topic": "tone"},
                            content="Tone is warm, direct and evidence-first.")
    log = service.remember(project=p, niche="gtm/reddit", type="log",
                           content="Posted the pricing teardown in r/SaaS on 2026-10-01.")
    idea = service.remember(project=p, niche=None, type="idea", content=ideas(1, seed=3)[0].text)
    ref = service.remember(project=p, niche=None, type="runbook",
                           content="Release runbook lives in docs/ops/release.md.")
    pref = service.remember(project="global", niche=None, type="preference",
                            metadata={"aspect": "read-shapes-test"},
                            content="Prefer plain words over jargon in every deliverable.")
    pat = service.remember(project="global", niche=None, type="pattern",
                           content="Teardown posts with real pricing numbers earn replies.")
    global_items += [_item_no(pref.id), _item_no(pat.id)]
    words = ideas(1, seed=3)[0].text.split()

    pack = service.context(p, niche="gtm/reddit", hint=" ".join(words[:6]) + " teardown pricing")
    by_id = {i.id: i.item for i in pack.pinned + pack.matches + pack.references}
    by_id.update({i.id: i.item for d in pack.digests for i in d.items})

    assert by_id[rule.id] == f"#{_item_no(rule.id)}"
    assert by_id[log.id] == f"#{_item_no(log.id)}"
    assert by_id[idea.id] == f"#{_item_no(idea.id)}"
    assert by_id[ref.id] == f"#{_item_no(ref.id)}"
    # global rows are named with their project, so they can't be taken for this one's
    assert by_id[pref.id] == f"global#{_item_no(pref.id)}"
    assert by_id[pat.id] == f"global#{_item_no(pat.id)}"
    assert all(item for item in by_id.values())


def test_recall_and_find_claims_name_each_item(shaped):
    p = shaped
    service.create_type(p, "claims", kind="note")
    texts = notes(3, seed=14)
    saved = [service.remember(project=p, niche=None, type="claims", content=t) for t in texts]
    first = saved[0]
    newer = service.update(first.id, content=texts[0] + " Confirmed again in October.")

    browse = service.recall(p, type="claims")
    assert {r.id: r.item for r in browse.results} == {
        **{s.id: f"#{_item_no(s.id)}" for s in saved[1:]}, newer.id: f"#{_item_no(first.id)}"}
    search = service.recall(p, query=texts[1])
    assert search.results and all(r.item == f"#{_item_no(r.id)}" for r in search.results)

    claims = service.find_claims(p, texts[0], include_superseded=True)
    hit = {c.id: c for c in claims.claims}
    # the superseded wording names the same item as its live replacement
    assert hit[first.id].status == "superseded" and f"{p}{hit[first.id].item}" == newer.item


def test_qualified_reference_edits_the_global_item_not_the_local_one(shaped, global_items):
    p = shaped
    pref = service.remember(project="global", niche=None, type="preference",
                            metadata={"aspect": "qualified-ref-test"},
                            content="Prefer short status updates with one clear ask.")
    n = _item_no(pref.id)
    global_items.append(n)
    # make the local project hold an item with the SAME number
    with tx() as cur:
        cur.execute("UPDATE fg_projects SET next_item_no = %s WHERE slug = %s", (n, p))
    local = service.remember(project=p, niche=None, type="idea", content=notes(1, seed=15)[0])
    assert _item_no(local.id) == n

    r = service.update(f"global#{n}", project=p,
                       content="Prefer short status updates that end with one clear ask.")
    assert r.status.value == "updated" and r.item == f"global#{n}"
    assert [v["live"] for v in _versions("global", n)] == [False, True]
    assert [v["live"] for v in _versions(p, n)] == [True]  # the local #n is untouched

    gone = service.forget(f"global#{n}", project=p)
    assert gone["item"] == f"global#{n}" and gone["forgotten"]
    assert [v["live"] for v in _versions(p, n)] == [True]
    with pytest.raises(NotFound, match=f"global#{n} was forgotten"):
        service.update(f"global#{n}", content="Too late.")


def test_items_never_link_across_projects(shaped, global_items):
    p = shaped
    pref = service.remember(project="global", niche=None, type="preference",
                            metadata={"aspect": "cross-project-test"},
                            content="Prefer one decision per meeting note.")
    global_items.append(_item_no(pref.id))
    local = service.remember(project=p, niche=None, type="rule", metadata={"topic": "notes"},
                             content="Meeting notes list decisions first.")
    before = fetch_all("SELECT id, expired_at FROM fg_memories ORDER BY id")
    links = fetch_one("SELECT count(*) AS n FROM fg_links")["n"]

    with pytest.raises(InvalidInput, match="different projects"):
        service.update(local.item, project=p, merged_into=f"global#{_item_no(pref.id)}")
    r = service.remember(project=p, niche=None, type="rule", metadata={"topic": "notes"},
                         content="Meeting notes open with the decisions taken.",
                         supersedes=f"global#{_item_no(pref.id)}")
    assert r.status.value == "rejected" and "another project" in r.reason

    assert fetch_all("SELECT id, expired_at FROM fg_memories ORDER BY id") == before
    assert fetch_one("SELECT count(*) AS n FROM fg_links")["n"] == links


def test_an_unqualified_merge_target_is_the_callers_item(shaped, global_items):
    """Merging 'global#a' into '#b' while working in project p means p's #b. Reading
    '#b' in global instead would silently retire a global item into an unrelated one."""
    p = shaped
    a = service.remember(project="global", niche=None, type="preference",
                         metadata={"aspect": "merge-frame-a"},
                         content="Prefer weekly summaries over daily ones.")
    b = service.remember(project="global", niche=None, type="preference",
                         metadata={"aspect": "merge-frame-b"},
                         content="Prefer tables for comparisons of three or more options.")
    na, nb = _item_no(a.id), _item_no(b.id)
    global_items += [na, nb]
    with tx() as cur:
        cur.execute("UPDATE fg_projects SET next_item_no = %s WHERE slug = %s", (nb, p))
    local = service.remember(project=p, niche=None, type="rule", metadata={"topic": "summaries"},
                             content="Status summaries go out weekly.")
    assert _item_no(local.id) == nb
    before = fetch_all("SELECT id, expired_at FROM fg_memories ORDER BY id")
    links = fetch_one("SELECT count(*) AS n FROM fg_links")["n"]

    with pytest.raises(InvalidInput, match="different projects"):
        service.update(f"global#{na}", project=p, merged_into=f"#{nb}")
    assert fetch_all("SELECT id, expired_at FROM fg_memories ORDER BY id") == before
    assert fetch_one("SELECT count(*) AS n FROM fg_links")["n"] == links

    # named in its own frame, the merge is between two global items and goes ahead
    r = service.update(f"global#{na}", project=p, merged_into=f"global#{nb}")
    assert r.item == f"global#{nb}" and r.note.startswith(f"global#{na} merged into global#{nb}: ")


def test_reference_spelling(shaped, global_items):
    pref = service.remember(project="global", niche=None, type="preference",
                            metadata={"aspect": "ref-spelling"},
                            content="Prefer ISO dates in written records.")
    n = _item_no(pref.id)
    global_items.append(n)
    r = service.get_items([f"Global#{n}", f" GLOBAL#{n} "])
    assert [d.id for d in r.items] == [pref.id, pref.id] and r.errors == []
    # only ASCII digits are item numbers
    with pytest.raises(InvalidInput, match="not an item reference"):
        service.update("#\u0661", project=shaped, content="x is fine")
    with pytest.raises(NotFound, match="^no item global#999999$"):
        service.update("global#999999", content="x is fine")


def test_unknown_qualified_project_is_named(shaped):
    with pytest.raises(NotFound, match="no project 'nosuchproject'"):
        service.update("nosuchproject#3", content="x is fine")


def test_a_clash_in_a_qualified_edit_names_the_other_item_in_the_same_frame(shaped, global_items):
    p = shaped
    a = service.remember(project="global", niche=None, type="preference",
                         metadata={"aspect": "clash-a"}, content="Prefer metric units everywhere.")
    b = service.remember(project="global", niche=None, type="preference",
                         metadata={"aspect": "clash-b"}, content="Prefer UTC in every timestamp.")
    na, nb = _item_no(a.id), _item_no(b.id)
    global_items += [na, nb]
    with pytest.raises(InvalidInput, match=f"global#{nb} already holds subject"):
        service.update(f"global#{na}", project=p, metadata={"aspect": "clash-b"})
