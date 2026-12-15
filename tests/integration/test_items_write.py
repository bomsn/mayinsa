"""The P3b write path: stable items, long-form bodies, lifecycle status, typed fields,
write origin, similar candidates, explicit versions, merges and batches.

Each test drives the service the way an interface does and checks stored state by SQL.
"""

from __future__ import annotations

import threading

import pytest

from mayinsa.core import service
from mayinsa.core.errors import Conflict, InvalidInput, NotFound
from tests.sql import fetch_all, fetch_one
from mayinsa.identity import Caller, acting_as
from tests.scenarios.generators import ideas, long_form_body


@pytest.fixture()
def kinds(project):
    service.create_type(project, "idea", kind="item")
    service.create_type(project, "rule", kind="rule", subject_keys=["topic"])
    service.create_type(project, "log", kind="record")
    service.create_type(project, "note", kind="note")
    return project


def _row(memory_id: str) -> dict:
    return fetch_one("SELECT *, id::text AS id FROM fg_memories WHERE id = %s", (memory_id,))


def _live(project: str, type_: str) -> list[dict]:
    return fetch_all(
        "SELECT m.item_no, m.content, m.status, m.origin FROM fg_memories m "
        "JOIN fg_projects p ON p.id = m.project_id JOIN fg_types t ON t.id = m.type_id "
        "WHERE p.slug = %s AND t.slug = %s AND m.expired_at IS NULL ORDER BY m.item_no",
        (project, type_))


def _save(project, type_, text, **kw):
    return service.remember(project=project, niche=kw.pop("niche", None), type=type_,
                            content=text, **kw)


def _pinned(project) -> set[str]:
    return {i.text for i in service.context(project).pinned}


# --------------------------------------------------------------------------- items


def test_every_version_shares_the_item_number_and_any_reference_works(kinds):
    p = kinds
    first = _save(p, "idea", ideas(1, seed=5)[0].text)
    assert first.status.value == "stored" and first.item == "#1"
    by_number = service.update("#1", project=p, content="Run the Reddit series weekly.")
    by_old_id = service.update(first.id, content="Run the Reddit series biweekly.")
    assert by_number.item == "#1"
    # named by a version id alone, the answer says which project's #1 it is
    assert by_old_id.item == f"{p}#1"
    assert by_number.followed_to is None
    assert by_old_id.followed_to == f"{p}#1"  # the id named an older version
    assert [r["content"] for r in _live(p, "idea")] == ["Run the Reddit series biweekly."]


def test_bad_references_are_explained(kinds, project):
    p = kinds
    a = _save(p, "idea", ideas(1, seed=6)[0].text)
    with pytest.raises(InvalidInput, match="pass the project"):
        service.update("#1", content="x is fine")
    with pytest.raises(InvalidInput, match="not an item reference"):
        service.update("the plan", project=p, content="x is fine")
    with pytest.raises(NotFound, match="#99"):
        service.update("#99", project=p, content="x is fine")
    service.create_project(f"{p}-other")
    try:
        with pytest.raises(NotFound, match="in this project"):
            service.update(a.id, project=f"{p}-other", content="x is fine")
    finally:
        service.forget(a.id)
        from tests.sql import tx
        with tx() as cur:
            cur.execute("DELETE FROM fg_projects WHERE slug = %s", (f"{p}-other",))


# --------------------------------------------------------------------------- body


def test_long_form_body_is_kept_verbatim(kinds):
    body = long_form_body()  # prose the summary lint rejects, a git SHA, a trailing space
    r = _save(kinds, "idea", "Plan: weekly Reddit data series, recycled as carousels.", body=body)
    assert r.status.value == "stored", r.reason
    assert _row(r.id)["body"] == body


def test_body_checks_secrets_and_size_only(kinds):
    p = kinds
    sha = "3f9c2a7be41d08c6f5a1e2d3c4b5a6978877665a"
    assert _save(p, "note", f"Summary quoting commit {sha}.").status.value == "rejected"
    leak = _save(p, "note", "Deploy key rotation happened.", body="key: sk-" + "a" * 30)
    assert leak.status.value == "rejected" and "secret" in leak.reason
    huge = _save(p, "note", "Huge write-up of the launch.", body="x" * 16001)
    assert huge.status.value == "rejected" and "body too long" in huge.reason
    blank = _save(p, "note", "Blank body means none.", body="   \n ")
    assert _row(blank.id)["body"] is None


# --------------------------------------------------------------------------- status


def test_status_defaults_and_validation(kinds):
    p = kinds
    item = _save(p, "idea", ideas(1, seed=7)[0].text)
    assert _row(item.id)["status"] == "open"
    log = _save(p, "log", "Shipped the pricing page on 2026-10-01.")
    assert _row(log.id)["status"] is None
    bad = _save(p, "idea", ideas(2, seed=7)[1].text, status="finished")
    assert bad.status.value == "rejected" and "open, active, parked, done, dropped" in bad.reason
    no_lifecycle = _save(p, "log", "Shipped the docs page.", status="done")
    assert no_lifecycle.status.value == "rejected" and "no status" in no_lifecycle.reason
    done = service.update(item.item, project=p, status="done")
    assert _row(done.id)["status"] == "done"
    assert _row(done.id)["content"] == _row(item.id)["content"]


# --------------------------------------------------------------------------- fields


def test_roi_fields_are_validated_and_carried_across_versions(kinds):
    p = kinds
    r = _save(p, "idea", ideas(1, seed=8)[0].text, fields={"impact": 4, "effort": 2})
    stored = _row(r.id)["fields"]
    assert stored["impact"] == 4 and stored["effort"] == 2 and "scored_at" in stored
    for bad, msg in (({"impact": 7}, "1-5"), ({"impact": "high"}, "1-5"),
                     ({"impact": True}, "1-5"), ({"reach": 3}, "allowed: confidence, effort, impact")):
        res = _save(p, "idea", ideas(2, seed=8)[1].text, fields=bad)
        assert res.status.value == "rejected" and msg in res.reason, (bad, res.reason)
    v2 = service.update(r.item, project=p, fields={"confidence": 3, "effort": None},
                        content="Same idea, reworded for the planning review.")
    f = _row(v2.id)["fields"]
    assert f["impact"] == 4 and f["confidence"] == 3 and "effort" not in f


def test_resaving_with_new_scores_or_body_makes_a_version_not_a_noop(kinds):
    p = kinds
    text = ideas(1, seed=9)[0].text
    a = _save(p, "idea", text, body="First rationale.")
    same = _save(p, "idea", text)
    assert same.status.value == "deduped" and same.item == a.item
    richer = _save(p, "idea", text, fields={"impact": 5, "effort": 1, "confidence": 4})
    assert richer.status.value == "updated" and richer.item == a.item
    row = _row(richer.id)
    assert row["body"] == "First rationale." and row["fields"]["impact"] == 5
    touched = _save(p, "idea", text)
    assert touched.status.value == "deduped"
    assert _row(richer.id)["last_touched_at"] is not None


def test_a_new_version_keeps_the_key_and_metadata_it_does_not_restate(kinds):
    """Adding a body (or superseding explicitly) without restating metadata used to
    strip the rule's key, so the next keyed correction created a second live rule."""
    p = kinds
    a = _save(p, "rule", "Ship on Tuesdays.", metadata={"topic": "release day", "owner": "ops"})
    enriched = _save(p, "rule", "Ship on Tuesdays.", body="Tuesday leaves a full week to watch.")
    row = _row(enriched.id)
    assert enriched.status.value == "updated" and enriched.item == a.item
    assert row["subject"] == "release day" and row["metadata"] == {"topic": "release day", "owner": "ops"}
    corrected = _save(p, "rule", "Ship on Wednesdays.", metadata={"topic": "release day"})
    assert corrected.status.value == "updated" and corrected.item == a.item
    explicit = _save(p, "rule", "Ship on Thursdays.", supersedes=a.item)
    assert _row(explicit.id)["subject"] == "release day"
    assert [r["content"] for r in _live(p, "rule")] == ["Ship on Thursdays."]
    # metadata alone is new information too
    idea = _save(p, "idea", "Write the pricing teardown post.", metadata={"channel": "blog"})
    more = _save(p, "idea", "Write the pricing teardown post.", metadata={"owner": "ali"})
    assert more.status.value == "updated" and more.item == idea.item
    assert _row(more.id)["metadata"] == {"channel": "blog", "owner": "ali"}


def test_an_explicit_key_survives_versions_that_do_not_name_one(kinds):
    p = kinds
    service.create_type(p, "voice", kind="rule", subject_keys=["platform"])
    a = _save(p, "voice", "Reddit voice is dry and specific.", subject="reddit-voice",
              metadata={"platform": "reddit"})
    enriched = _save(p, "voice", "Reddit voice is dry and specific.", body="Wry beats salesy.")
    assert enriched.item == a.item and _row(enriched.id)["subject"] == "reddit-voice"
    explicit = _save(p, "voice", "Reddit voice is dry, specific and brief.", supersedes=a.item)
    assert _row(explicit.id)["subject"] == "reddit-voice"


def test_a_new_version_cannot_take_a_key_another_rule_holds(kinds):
    p = kinds
    _save(p, "rule", "Ship on Tuesdays.", metadata={"topic": "release day"})
    other = _save(p, "rule", "Reply within a day.", metadata={"topic": "replies"})
    stolen = _save(p, "rule", "Reply within a day.", metadata={"topic": "release day"},
                   body="Moved under release day by mistake.")
    assert stolen.status.value == "rejected" and "already holds the key" in stolen.reason
    assert _row(other.id)["subject"] == "replies"


# --------------------------------------------------------------------------- origin


def test_agent_rules_wait_as_proposals_and_never_displace_user_rules(kinds):
    p = kinds
    user = _save(p, "rule", "Posts open with a concrete number from our data.",
                 metadata={"topic": "hooks"})
    assert _row(user.id)["status"] == "active" and _row(user.id)["origin"] == "user"
    inferred = _save(p, "rule", "Posts open with a question to drive replies.",
                     metadata={"topic": "hooks"}, origin="agent")
    assert inferred.status.value == "stored" and "proposal" in inferred.note
    assert _row(inferred.id)["status"] == "proposed" and _row(inferred.id)["subject"] is None
    pinned = _pinned(p)
    assert "Posts open with a concrete number from our data." in pinned
    assert "Posts open with a question to drive replies." not in pinned
    link = fetch_one("SELECT kind FROM fg_links l JOIN fg_projects p ON p.id = l.project_id "
                     "WHERE p.slug = %s AND from_item = %s AND to_item = %s",
                     (p, int(inferred.item[1:]), int(user.item[1:])))
    assert link["kind"] == "relates"
    # an agent can add detail to the user's rule, but not its reason (the body reads as
    # the user's +why), and not retire it on its own
    why = _save(p, "rule", "Posts open with a concrete number from our data.",
                metadata={"topic": "hooks"}, origin="agent", body="Numbers out-pull questions 3:1.")
    assert why.status.value == "rejected" and "change its reason" in why.reason
    detail = _save(p, "rule", "Posts open with a concrete number from our data.",
                   metadata={"topic": "hooks", "evidence": "q3 posts"}, origin="agent")
    assert detail.status.value == "updated" and _row(detail.id)["origin"] == "user"
    assert _row(detail.id)["body"] is None
    retire = _save(p, "rule", "Posts open with a concrete number from our data.",
                   metadata={"topic": "hooks"}, origin="agent", status="retired")
    assert retire.status.value == "rejected" and "Ask the user" in retire.reason


def test_the_user_restating_a_proposal_puts_it_in_force(kinds):
    p = kinds
    text = "Reply to every comment within a day."
    _save(p, "rule", text, metadata={"topic": "replies"}, origin="agent")
    assert text not in _pinned(p)
    confirmed = _save(p, "rule", text, metadata={"topic": "replies"})
    assert confirmed.status.value == "updated" and _row(confirmed.id)["status"] == "active"
    assert text in _pinned(p)


def test_origin_and_client_come_from_the_caller(kinds):
    with acting_as(Caller(actor="user:42", client="claude-code/2.1")):
        r = _save(kinds, "note", "Cloudflare caches the pricing page for an hour.")
    row = _row(r.id)
    assert (row["created_by"], row["client"], row["origin"]) == ("user:42", "claude-code/2.1", "user")
    bad = _save(kinds, "note", "Cloudflare caches the docs.", origin="import")
    assert bad.status.value == "rejected" and "user, agent" in bad.reason


# --------------------------------------------------------------------------- similar


def test_a_reworded_resave_points_at_the_original(kinds):
    p = kinds
    idea = ideas(1, seed=9)[0]
    original = _save(p, "idea", idea.text)
    again = _save(p, "idea", idea.reworded)
    assert again.status.value == "stored"
    assert [s.item for s in again.similar] == [original.item]
    assert 0.60 <= again.similar[0].similarity < 0.82
    link = fetch_one("SELECT kind FROM fg_links l JOIN fg_projects p ON p.id = l.project_id "
                     "WHERE p.slug = %s AND from_item = %s AND to_item = %s",
                     (p, int(again.item[1:]), int(original.item[1:])))
    assert link["kind"] == "possible_dup"


def test_distinct_items_and_records_get_no_candidates(kinds):
    p = kinds
    for i in ideas(12, seed=13):
        assert _save(p, "idea", i.text).similar == []
    _save(p, "log", "2026-10-01 reddit post about citation share, 40 upvotes.")
    templated = _save(p, "log", "2026-10-02 reddit post about citation share, 52 upvotes.")
    assert templated.similar == []


# --------------------------------------------------------------------------- versions


def test_explicit_supersedes_chains_to_one_item(kinds):
    p = kinds
    v1, v2, v3 = (i.text for i in ideas(3, seed=21))
    a = _save(p, "idea", v1)
    b = _save(p, "idea", v2, supersedes=a.item)
    c = _save(p, "idea", v3, supersedes=a.id)  # an old id still names the item
    assert a.item == b.item == c.item and c.followed_to == a.item
    assert [r["content"] for r in _live(p, "idea")] == [v3]
    assert c.replaced.startswith(f"{a.item}: ")
    wrong = _save(p, "note", "A note can't replace an idea.", supersedes=a.item)
    assert wrong.status.value == "rejected" and "same type" in wrong.reason


def test_supersedes_refuses_to_duplicate_another_live_item(kinds):
    p = kinds
    one, two = (i.text for i in ideas(2, seed=22))
    a = _save(p, "idea", one)
    _save(p, "idea", two)
    clash = _save(p, "idea", two, supersedes=a.item)
    assert clash.status.value == "rejected" and "already live" in clash.reason


def _niche_of(memory_id: str) -> str | None:
    row = fetch_one("SELECT n.slug FROM fg_memories m LEFT JOIN fg_niches n ON n.id = m.niche_id "
                    "WHERE m.id = %s", (memory_id,))
    return row["slug"]


def test_keyed_correction_keeps_the_wider_scope(kinds):
    p = kinds
    for path in ("gtm/reddit", "blog"):
        service.create_niche(p, path)
    # corrected from inside a niche: the project-wide rule stays project-wide
    old = _save(p, "rule", "Pricing starts at $49 per month.", metadata={"topic": "pricing"})
    new = _save(p, "rule", "Pricing starts at $59 per month.", metadata={"topic": "pricing"},
                niche="gtm/reddit")
    assert new.status.value == "updated" and new.item == old.item
    assert new.replaced == f"{old.item}: Pricing starts at $49 per month."
    assert new.moved_from_niche is None and _niche_of(new.id) is None
    assert "kept in (project-wide)" in new.note
    assert "Pricing starts at $59 per month." in _pinned(p)
    # corrected at a wider scope: it widens, and says where it came from
    narrow = _save(p, "rule", "Reddit replies stay under 80 words.", metadata={"topic": "length"},
                   niche="gtm/reddit")
    wide = _save(p, "rule", "Replies stay under 80 words everywhere.", metadata={"topic": "length"})
    assert wide.item == narrow.item and wide.moved_from_niche == "gtm/reddit"
    # nothing about scope to report; only the advice to add the reason (it has no body)
    assert _niche_of(wide.id) is None and [n.code for n in wide.notes] == ["no_reason"]
    # corrected from a sibling area: it stays where it was
    side = _save(p, "rule", "Reddit posts carry no links.", metadata={"topic": "links"},
                 niche="gtm/reddit")
    again = _save(p, "rule", "Reddit posts carry no links at all.", metadata={"topic": "links"},
                  niche="blog")
    assert again.item == side.item and _niche_of(again.id) == "gtm/reddit"
    assert "kept in gtm/reddit" in again.note
    # the same text with only a new score echoes nothing as replaced
    scored = _save(p, "rule", "Reddit posts carry no links at all.", metadata={"topic": "links"},
                   niche="gtm/reddit", body="Links get posts removed by the karma filter.")
    assert scored.status.value == "updated" and scored.replaced is None


# --------------------------------------------------------------------------- merge / forget


def test_merging_retires_an_item_into_another(kinds):
    p = kinds
    a, b = (_save(p, "idea", i.text) for i in ideas(2, seed=23))
    merged = service.update(a.item, project=p, merged_into=b.item)
    assert merged.item == b.item and merged.note.startswith(f"{a.item} merged into {b.item}: ")
    assert merged.replaced is None  # a merge replaces no text: it retires one item into another
    via_old = service.update(a.id, fields={"impact": 3})  # a's old id now lands on b
    assert via_old.item == f"{p}{b.item}" and via_old.followed_to == f"{p}{b.item}"
    with pytest.raises(InvalidInput, match="itself"):
        service.update(b.item, project=p, merged_into=b.id)
    with pytest.raises(InvalidInput, match="separately"):
        service.update(b.item, project=p, merged_into=a.item, status="done")
    service.forget(b.item, project=p)
    with pytest.raises(NotFound, match="since forgotten"):
        service.update(a.item, project=p, status="done")


def test_forget_by_item_and_hard_delete_removes_every_version(kinds):
    p = kinds
    a = _save(p, "idea", ideas(1, seed=24)[0].text)
    service.update(a.item, project=p, content="The idea, second wording.")
    gone = service.forget(a.item, project=p)
    assert gone["forgotten"] and gone["item"] == a.item
    with pytest.raises(NotFound, match="forgotten"):
        service.forget(a.item, project=p)
    b = _save(p, "idea", ideas(2, seed=24)[1].text)
    service.update(b.item, project=p, content="Another idea, reworded once.")
    purged = service.forget(b.id, force=True, actor="test")
    assert purged["deleted"] and purged["versions"] == 2
    assert fetch_one("SELECT count(*) AS n FROM fg_memories m JOIN fg_projects p ON p.id = m.project_id "
                     "WHERE p.slug = %s AND m.item_no = %s", (p, int(b.item[1:])))["n"] == 0
    # audit rows outlive their project by design, so scope to this test's project
    pid = fetch_one("SELECT id::text AS id FROM fg_projects WHERE slug = %s", (p,))["id"]
    audits = fetch_all("SELECT action FROM fg_audit_log WHERE actor = 'test' "
                       "AND detail->>'item_no' = %s AND detail->>'project_id' = %s",
                       (b.item[1:], pid))
    assert [x["action"] for x in audits] == ["delete", "delete"]


# --------------------------------------------------------------------------- update details


def test_update_moves_clears_and_reports_noops(kinds):
    p = kinds
    service.create_niche(p, "gtm")
    a = _save(p, "idea", ideas(1, seed=25)[0].text, body="Why we want it.")
    noop = service.update(a.item, project=p, status="open")
    assert noop.status.value == "deduped" and "nothing changed" in noop.note
    moved = service.update(a.item, project=p, niche="gtm", body="")
    row = _row(moved.id)
    assert row["body"] is None
    assert fetch_one("SELECT slug FROM fg_niches WHERE id = %s", (row["niche_id"],))["slug"] == "gtm"
    with pytest.raises(NotFound, match="gtm/redit"):
        service.update(a.item, project=p, niche="gtm/redit")
    # "/" moves it back to the whole project ("" is what clients send for "not given")
    assert service.update(a.item, project=p, niche="").status.value == "deduped"
    back = service.update(a.item, project=p, niche="/")
    assert back.status.value == "updated" and _row(back.id)["niche_id"] is None


def test_concurrent_edits_of_one_item_all_land_in_order(kinds):
    p = kinds
    a = _save(p, "idea", ideas(1, seed=26)[0].text)
    errors: list[str] = []

    def edit(n: int) -> None:
        try:
            service.update(a.item, project=p, fields={"impact": n})
        except Conflict:
            pass  # a typed, retryable refusal is acceptable; a wrong error is not
        except Exception as e:  # noqa: BLE001
            errors.append(repr(e))

    threads = [threading.Thread(target=edit, args=(n,)) for n in (1, 2, 3, 4, 5)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []
    live = _live(p, "idea")
    assert len(live) == 1 and live[0]["item_no"] == int(a.item[1:])


# --------------------------------------------------------------------------- batch


def test_batch_saves_each_entry_on_its_own(kinds):
    p = kinds
    service.create_niche(p, "gtm/reddit")
    texts = [i.text for i in ideas(3, seed=27)]
    results = service.remember_many(p, [
        {"type": "idea", "niche": None, "content": texts[0]},
        {"type": "idea", "niche": "gtm/redit", "content": texts[1]},  # typo'd niche
        {"type": "idea", "niche": "gtm/reddit", "content": texts[2], "fields": {"impact": 2}},
    ])
    assert [r.status.value for r in results] == ["stored", "rejected", "stored"]
    assert "gtm/reddit" in results[1].reason
    with pytest.raises(InvalidInput, match="at most 25"):
        service.remember_many(p, [{"type": "idea", "niche": None, "content": "x"}] * 26)
    bad_key = service.remember_many(p, [{"type": "idea", "niche": None, "content": "y", "colour": 1}])
    assert bad_key[0].status.value == "rejected" and "colour" in bad_key[0].reason


def test_a_type_with_a_malformed_field_declaration_is_refused(project):
    with pytest.raises(InvalidInput, match="min <= max"):
        service.create_type(project, "scored", kind="item",
                            content_schema={"typed_fields": {"reach": {"min": 0}}})


def test_ledger_types_keep_their_own_fields_key(project):
    """content_schema['fields'] already lists a ledger's metadata fields; typed-field
    declarations live under 'typed_fields' so the two never collide."""
    r = service.log_entry(project=project, date="2026-10-05", platform="reddit",
                          claim="Ledger still writes in a fresh project", number="1%")
    assert r.status.value == "stored", r.reason


# --------------------------------------------------------------------------- review fixes


@pytest.mark.parametrize("with_key", [True, False])
def test_confirming_a_proposal_replaces_the_rule_it_was_proposed_against(kinds, with_key):
    """Restating an agent's proposal means "this replaces my rule": one rule in force,
    keeping its number and key, never two contradictory pins and never a 500."""
    p = kinds
    mine = _save(p, "rule", "Indent with two spaces.", metadata={"topic": "indent"})
    proposal = _save(p, "rule", "Indent with four spaces.", metadata={"topic": "indent"},
                     origin="agent")
    confirmed = _save(p, "rule", "Indent with four spaces.",
                      metadata={"topic": "indent"} if with_key else None)
    assert confirmed.status.value == "updated" and confirmed.item == mine.item
    assert confirmed.notes[0].text == (f"{proposal.item} confirmed: it replaces {mine.item}, "
                                       "which keeps its number")
    assert [n.code for n in confirmed.notes] == [None, "no_reason"]  # neither gave a reason
    live = _live(p, "rule")
    assert [(r["content"], r["status"], r["origin"]) for r in live] == [
        ("Indent with four spaces.", "active", "user")]
    assert _row(confirmed.id)["subject"] == "indent"
    assert "Indent with two spaces." not in _pinned(p)
    # the proposal's number now leads to the rule
    assert service.update(proposal.item, project=p, fields={"impact": 2}).item == mine.item


def test_external_ids_never_collide_across_items(kinds):
    p = kinds
    mine = _save(p, "rule", "Refunds within 14 days.", metadata={"topic": "refunds"},
                 external_id="policy-7")
    proposal = _save(p, "rule", "Refunds within 30 days.", metadata={"topic": "refunds"},
                     external_id="policy-7", origin="agent")
    assert proposal.status.value == "stored" and _row(proposal.id)["external_id"] is None
    other = _save(p, "rule", "Shipping in 3 days.", metadata={"topic": "shipping"},
                  external_id="policy-9")
    clash = _save(p, "rule", "Shipping in 5 days.", supersedes=other.item,
                  external_id="policy-7")
    assert clash.status.value == "rejected" and "external id" in clash.reason
    enriched = _save(p, "rule", "Refunds within 14 days.", body="Card networks allow it.")
    assert enriched.item == mine.item and _row(enriched.id)["external_id"] == "policy-7"


def test_forget_and_merge_never_act_on_the_merge_target(kinds):
    """Acting on a merged item acts on that item only: forgetting it withdraws it from
    the target's history (force deletes it), and the target is never touched."""
    p = kinds
    a, b = (_save(p, "idea", i.text) for i in ideas(2, seed=41))
    service.update(a.item, project=p, merged_into=b.item)
    with pytest.raises(NotFound, match=f"merged into {b.item}"):
        service.update(a.item, project=p, merged_into=b.item)
    gone = service.forget(a.id)
    assert gone["item"] == f"{p}{a.item}" and gone["forgotten"] is True
    assert [r["item_no"] for r in _live(p, "idea")] == [int(b.item[1:])]
    deleted = service.forget(a.item, project=p, force=True)
    assert deleted["deleted"] is True and deleted["versions"] == 1
    assert _row(a.id) is None and [r["item_no"] for r in _live(p, "idea")] == [int(b.item[1:])]


def test_an_agent_can_never_put_a_rule_in_force_or_change_a_users_rule(kinds):
    p = kinds
    forced = _save(p, "rule", "Always cite two sources.", metadata={"topic": "sources"},
                   origin="agent", status="active")
    assert forced.status.value == "rejected" and "only the user" in forced.reason
    proposal = _save(p, "rule", "Always cite two sources.", metadata={"topic": "sources"},
                     origin="agent")
    self_promote = service.update(proposal.item, project=p, status="active", origin="agent")
    assert self_promote.status.value == "rejected"
    mine = _save(p, "rule", "Posts go out at 9am.", metadata={"topic": "timing"})
    for change in ({"content": "Posts go out at noon."}, {"status": "retired"}):
        res = service.update(mine.item, project=p, origin="agent", **change)
        assert res.status.value == "rejected" and "can't change it" in res.reason
    reason = service.update(mine.item, project=p, origin="agent", body="Morning gets 2x reach.")
    assert reason.status.value == "rejected" and "can't change it" in reason.reason
    detail = service.update(mine.item, project=p, origin="agent", metadata={"evidence": "q3"})
    assert detail.status.value == "updated" and _row(detail.id)["origin"] == "user"
    assert _row(detail.id)["body"] is None
    assert "Posts go out at 9am." in _pinned(p)


def test_replaying_the_same_scores_is_not_a_new_version(kinds):
    p = kinds
    text = ideas(1, seed=42)[0].text
    a = _save(p, "idea", text, fields={"impact": 3})
    replay = _save(p, "idea", text, fields={"impact": 3})
    assert replay.status.value == "deduped" and replay.id == a.id
    noop = service.update(a.item, project=p, fields={"impact": 3})
    assert noop.status.value == "deduped"


def test_retries_that_never_converge_are_a_conflict_not_a_raw_error(kinds, monkeypatch):
    from mayinsa.core import memories
    from tests.sql import unique_violation

    def always_races(**kw):
        raise unique_violation()

    monkeypatch.setattr(memories, "_remember_once", always_races)
    monkeypatch.setattr(memories.time, "sleep", lambda s: None)
    with pytest.raises(Conflict):
        _save(kinds, "note", "A write that always loses its race.")


@pytest.mark.postgres_only  # the 0010 trigger that serves older builds sharing the database
def test_a_previous_build_edit_keeps_status_body_and_fields(kinds):
    """A rolled-back build edits by inserting a version unlinked, then linking it. It
    knows none of the v2 columns; the trigger carries them from the predecessor."""
    from tests.sql import tx

    p = kinds
    r = _save(p, "rule", "Retired: posts go out at 7am.", metadata={"topic": "early"},
              body="Tested in July.")
    service.update(r.item, project=p, status="retired")
    head = fetch_one(
        "SELECT m.id::text AS id, m.project_id::text AS pid, m.type_id::text AS tid "
        "FROM fg_memories m JOIN fg_projects x ON x.id = m.project_id "
        "WHERE x.slug = %s AND m.item_no = %s AND m.expired_at IS NULL", (p, int(r.item[1:])))
    with tx() as cur:
        cur.execute("UPDATE fg_memories SET expired_at = now() WHERE id = %s", (head["id"],))
        cur.execute("INSERT INTO fg_memories (project_id, type_id, subject, content, dedup_hash) "
                    "VALUES (%s, %s, 'early', 'Retired: posts went out at 7am.', %s) "
                    "RETURNING id::text AS id", (head["pid"], head["tid"], b"\x01" * 32))
        new_id = cur.fetchone()["id"]
        cur.execute("UPDATE fg_memories SET supersedes_id = %s WHERE id = %s",
                    (head["id"], new_id))
    row = _row(new_id)
    assert (row["status"], row["body"], row["origin"]) == ("retired", "Tested in July.", "user")
    assert row["item_no"] == int(r.item[1:])


def test_putting_a_proposal_in_force_by_update_replaces_the_rule_it_was_proposed_against(project):
    """Confirming through update(status='active') (the dashboard's Put in force, an agent
    told by the user) must mean what restating it means: never two contradictory rules."""
    service.create_type(project, "rule", kind="rule", subject_keys=["topic"])
    rule = service.remember(project=project, niche=None, type="rule", metadata={"topic": "post day"},
                            content="Reddit data posts go out on Tuesdays.")
    proposal = service.remember(project=project, niche=None, type="rule", origin="agent",
                                metadata={"topic": "post day"},
                                content="Reddit data posts go out on Thursdays instead.")
    assert proposal.item != rule.item and "proposal" in proposal.note
    confirmed = service.update(proposal.item, project=project, status="active")
    assert confirmed.item == rule.item and "confirmed" in confirmed.note
    in_force = [p.text for p in service.context(project).pinned if p.type == "rule"]
    assert in_force == ["Reddit data posts go out on Thursdays instead."]


def test_a_null_metadata_value_removes_the_key(project):
    """A new version merges metadata, and a null removes a key (JSON Merge Patch), as a
    null field removes a score: otherwise a key, once written, could never be taken away."""
    service.create_type(project, "notes", kind="note")
    text = "Pilot pricing notes for the agency tier."
    first = service.remember(project=project, niche=None, type="notes", content=text,
                             metadata={"title": "Pilot", "owner": "ops", "stage": None})
    edited = service.update(first.item, project=project, metadata={"title": None, "owner": "growth"})
    assert _row(edited.id)["metadata"] == {"owner": "growth", "stage": None}
    # restating it without a key it carries is a new version without that key
    again = service.remember(project=project, niche=None, type="notes", content=text,
                             metadata={"owner": None})
    assert again.status.value == "updated" and again.item == first.item
    assert _row(again.id)["metadata"] == {"stage": None}
    # a null for a key it doesn't have changes nothing
    assert service.update(first.item, project=project, metadata={"absent": None}).status.value == "deduped"
