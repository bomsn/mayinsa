"""Every line an agent reads says where it came from, and rules keep their reasons.

An agent trusts what memory tells it, so each line ends with its provenance: who declared
it (origin), when this version was saved, and through which client. A rule's reason is
what sessions lose first, so its body is marked ``+why`` and a rule saved without one
gets advice (never a block). Failed approaches have a type of their own.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from mayinsa import identity, post_deploy, presets
from mayinsa.core import render, service
from tests.sql import fetch_one, tx
from mayinsa.migrations.post_deploy import m2026_10_10_reasons_in_rule_descriptions as reasons
from tests.integration.provenance import saved_on

_AGENT = identity.Caller(actor="user:7", client="claude-code/2.0.14 (cli)")


def _save(project, type_, text, **kw):
    with identity.acting_as(_AGENT):
        r = service.remember(project=project, niche=kw.pop("niche", None), type=type_,
                             content=text, **kw)
    assert r.status.value in ("stored", "updated"), r.reason
    return r


def _lines(text: str, head: str) -> list[str]:
    """The lines of one pack section (up to the next blank line)."""
    return text.split(f"\n{head}", 1)[1].split("\n\n", 1)[0].splitlines()[1:]


def test_every_line_an_agent_reads_ends_with_its_provenance(project, global_items):
    service.create_niche(project, "gtm/reddit")
    why = _save(project, "preference", "Replies stay under 80 words.",
                metadata={"aspect": "length"}, body="Long replies get skimmed on Reddit.")
    bare = _save(project, "decision", "Postgres is the hosted store.", metadata={"topic": "db"})
    shipped = _save(project, "progress", "Shipped the pricing teardown carousel.",
                    niche="gtm/reddit", origin="agent")
    found = _save(project, "research", "Carousels outperform single images on pricing posts.",
                  body="Measured over six posts in September.")
    runbook = _save(project, "runbook", "Release steps live in docs/ops/release.md.",
                    metadata={"name": "release"})
    glob = _save("global", "preference", "Write dates as ISO 8601 in every project.",
                 metadata={"aspect": f"dates-{project}"})
    global_items.append(int(glob.item[1:]))

    pack = render.context(service.context(project, niche="gtm/reddit", hint="carousels"))
    tag = "[{} {} via claude-code]"
    assert pack.split("\n")[1] == render.PROVENANCE_LEGEND  # once, under the title
    assert pack.count(render.PROVENANCE_LEGEND) == 1
    rules = _lines(pack, "Rules in force")
    # a rule with a stored body says its reason is one get() away
    assert (f"{why.item} preference: Replies stay under 80 words. +why "
            + tag.format("user", saved_on(why.id))) in rules
    assert (f"{bare.item} decision: Postgres is the hosted store. "
            + tag.format("user", saved_on(bare.id))) in rules
    # global rules too, named as global items
    assert (f"global{glob.item} preference: Write dates as ISO 8601 in every project. "
            + tag.format("user", saved_on(glob.id))) in rules
    # records, matches and pointers alike; a note's body reads +body, not +why
    assert _lines(pack, "Recent progress") == [
        f"{shipped.item} @gtm/reddit: Shipped the pricing teardown carousel. "
        + tag.format("agent", saved_on(shipped.id))]
    assert (f"{found.item} research: Carousels outperform single images on pricing posts. +body "
            + tag.format("user", saved_on(found.id))) in _lines(pack, 'Matches for "carousels"')
    assert _lines(pack, "See also:") == [
        f"{runbook.item} runbook: Release steps live in docs/ops/release.md. "
        + tag.format("user", saved_on(runbook.id))]

    # the complete reads end the same way, with the legend on every page
    listed = service.list_items(project, kind="rule")
    assert render.ORIGIN_LEGEND in render.page(listed)
    assert (f"{why.item} preference active 0d: Replies stay under 80 words. [+why 35 chars] "
            + tag.format("user", saved_on(why.id))) in listed.items
    hits = service.search(project, "carousel")
    assert render.ORIGIN_LEGEND in render.search(hits)
    assert sorted(hits.items) == sorted([
        f"{shipped.item} progress @gtm/reddit 0d: Shipped the pricing teardown carousel. "
        + tag.format("agent", saved_on(shipped.id)),
        f"{found.item} research 0d: Carousels outperform single images on pricing posts. "
        "[+body 37 chars] " + tag.format("user", saved_on(found.id))])


def test_the_tag_shows_the_version_read_not_the_first(project):
    first = _save(project, "decision", "Postgres is the hosted store.", metadata={"topic": "db"},
                  origin="agent")
    with identity.acting_as(identity.Caller(client="cli")):
        edited = service.update(first.item, project=project, origin="user",
                                content="Postgres 17 is the hosted store.", status="active")
    assert edited.status.value == "updated", edited.reason
    pack = render.context(service.context(project))
    assert (f"{first.item} decision: Postgres 17 is the hosted store. "
            f"[user {saved_on(edited.id)} via cli]") in pack
    # an old version found by search keeps its own provenance
    old = [line for line in service.search(project, "Postgres", include_superseded=True).items
           if "old-version" in line]
    assert old == [f"{first.item} decision old-version 0d: Postgres is the hosted store. "
                   f"[agent {saved_on(first.id)} via claude-code]"]


def test_a_rule_saved_without_its_reason_is_advised_never_blocked(project):
    bare = _save(project, "decision", "Postgres is the hosted store.", metadata={"topic": "db"})
    assert bare.status.value == "stored" and [n.code for n in bare.notes] == ["no_reason"]
    assert "update(item, project, body=<the reason>)" in bare.note
    reasoned = _save(project, "decision", "Redis holds only rate limits.",
                     metadata={"topic": "redis"}, body="Losing it must never lose data.")
    assert reasoned.notes == []
    # a new version still without one is advised again; adding the reason settles it;
    # retiring a rule needs none
    with identity.acting_as(_AGENT):
        reworded = service.update(bare.item, project=project,
                                  content="Postgres 17 is the hosted store.")
        added = service.update(bare.item, project=project, body="One database to back up.")
        retired = service.update(reasoned.item, project=project, status="retired", body="")
    assert [n.code for n in reworded.notes] == ["no_reason"]
    assert added.notes == [] and retired.notes == []
    # a proposal is advised too, after it says it waits for the user
    proposal = _save(project, "preference", "Use tabs.", metadata={"aspect": "indent"},
                     origin="agent")
    assert [n.code for n in proposal.notes] == [None, "no_reason"]
    # anything but a rule: no advice
    assert _save(project, "idea", "Offer a yearly plan at two months free.").notes == []


def test_moving_or_keying_a_rule_asks_for_no_reason(project):
    """The advice is about a rule saying something without its reason. Moving it,
    keying it or re-scoping it says nothing new, so asking there is noise."""
    service.create_niche(project, "infra")
    bare = _save(project, "decision", "Postgres is the hosted store.")
    with identity.acting_as(_AGENT):
        moved = service.update(bare.item, project=project, niche="infra")
        keyed = service.update(bare.item, project=project, subject="database")
        widened = service.update(bare.item, project=project, niche="/")
        reworded = service.update(bare.item, project=project,
                                  content="Postgres 17 is the hosted store.")
    assert [r.status.value for r in (moved, keyed, widened)] == ["updated"] * 3
    assert moved.notes == keyed.notes == widened.notes == []
    assert [n.code for n in reworded.notes] == ["no_reason"]
    # putting a rule in force is the user stating it: the advice applies again
    proposal = _save(project, "preference", "Use tabs.", metadata={"aspect": "indent"},
                     origin="agent")
    confirmed = service.update(proposal.item, project=project, status="active")
    assert [n.code for n in confirmed.notes] == ["no_reason"]


def test_a_rules_reason_is_one_get_away(project):
    rule = _save(project, "decision", "Postgres is the hosted store.", metadata={"topic": "db"},
                 body="One database to back up; pgvector covers search.")
    pinned = service.context(project).pinned
    assert [i.body_chars for i in pinned if i.item == rule.item] == [48]
    detail = render.get(service.get_items([rule.item], project=project))
    assert "Body:\nOne database to back up; pgvector covers search." in detail
    assert "origin user, by user:7, via claude-code" in detail


def test_a_dead_end_is_kept_counted_and_found_before_it_is_tried_again(project):
    tried = _save(project, "dead-end", "Don't cache packs in Redis: invalidation lost edits.",
                  metadata={"approach": "redis pack cache"},
                  body="Tried in v0.3 with 2 workers; a write between reads served stale rules.")
    pack = render.context(service.context(project, hint="cache packs in redis"))
    assert ('1 dead end(s) recorded (approaches that failed): before trying an approach, check '
            'search_memory(project, query=<the approach>, type="dead-end").') in pack
    assert tried.item + " dead-end: Don't cache packs in Redis" in pack  # surfaces on its hint
    # restating it under its key updates it, not a second copy
    again = _save(project, "dead-end", "Don't cache packs in Redis: invalidation lost edits twice.",
                  metadata={"approach": "redis pack cache"})
    assert again.status.value == "updated" and again.item == tried.item
    # without the key it is its own entry, and the write says why
    loose = _save(project, "dead-end", "Don't render packs as JSON: 80% of it was overhead.")
    assert [n.code for n in loose.notes] == ["unkeyed"]
    assert "2 dead end(s) recorded" in render.context(service.context(project))


def test_a_project_from_another_preset_gains_dead_ends_on_first_write(project):
    gtm = project + "-gtm"
    service.create_project(gtm, preset="gtm")
    try:
        _save(gtm, "dead-end", "Don't post the teardown as a link: Reddit buried it.",
              metadata={"approach": "teardown link post"}, create_missing=True)
        row = fetch_one("SELECT t.kind, t.merge_mode, t.subject_keys FROM fg_types t JOIN "
                        "fg_projects p ON p.id = t.project_id WHERE p.slug = %s "
                        "AND t.slug = 'dead-end'", (gtm,))
        assert row == {"kind": "note", "merge_mode": "canonical", "subject_keys": ["approach"]}
        assert "1 dead end(s) recorded" in render.context(service.context(gtm))
    finally:
        with tx() as cur:
            cur.execute("DELETE FROM fg_projects WHERE slug = %s", (gtm,))


# --------------------------------------------------------------- data stage


_OLD_DECISION = ("A settled choice and its reason (scope, architecture, vendor). Current "
                 "truth: to change it, update the item or supersede it.")
_OLD_HARD = ("PROJECT-WIDE or per-area. A locked strategy decision per topic (current truth; "
             "supersede to change it).")


def _description(project, slug):
    return fetch_one("SELECT t.description FROM fg_types t JOIN fg_projects p "
                     "ON p.id = t.project_id WHERE p.slug = %s AND t.slug = %s",
                     (project, slug))["description"]


@pytest.mark.postgres_only  # a Postgres-era data step; SQLite's baseline seeds the new text
def test_the_data_stage_adds_the_reason_only_to_text_the_system_wrote(project):
    with tx() as cur:
        cur.execute("DELETE FROM fg_deploy_migrations WHERE id = %s", (reasons.ID,))
        # as an earlier build left them: the old preset text, a seeded GTM text, and a
        # description the user wrote themselves
        cur.execute("UPDATE fg_types t SET description = %s FROM fg_projects p WHERE "
                    "p.id = t.project_id AND p.slug = %s AND t.slug = 'decision'",
                    (_OLD_DECISION, project))
        cur.execute("UPDATE fg_types t SET description = 'Our own words.' FROM fg_projects p "
                    "WHERE p.id = t.project_id AND p.slug = %s AND t.slug = 'preference'",
                    (project,))
    service.create_type(project, "hard-decisions", kind="rule", subject_keys=["topic"],
                        description=_OLD_HARD)
    # the same slug and text on a type that holds notes, not rules: not a rule's text
    notes_project = project + "-notes"
    service.create_project(notes_project)
    service.create_type(notes_project, "hard-decisions", kind="note", description=_OLD_HARD)

    try:
        report = post_deploy.run(release_sha="test", modules=[reasons])
        notes_text = _description(notes_project, "hard-decisions")
    finally:
        with tx() as cur:
            cur.execute("DELETE FROM fg_projects WHERE slug = %s", (notes_project,))
    assert report["ok"], report
    assert _description(project, "decision") == presets.REGISTRY["default"].type("decision").description
    assert (_description(project, "hard-decisions")
            == presets.REGISTRY["gtm"].type("hard-decisions").description)
    assert _description(project, "preference") == "Our own words."
    assert notes_text == _OLD_HARD
    again = post_deploy.run(release_sha="test", modules=[reasons])
    assert again["results"][0]["status"] == post_deploy.ALREADY


@pytest.mark.postgres_only  # a Postgres-era data step; SQLite's baseline seeds the new text
def test_the_data_stage_refuses_to_settle_while_an_old_text_is_left(project):
    with tx() as cur:
        cur.execute("DELETE FROM fg_deploy_migrations WHERE id = %s", (reasons.ID,))
        cur.execute("UPDATE fg_types t SET description = %s FROM fg_projects p WHERE "
                    "p.id = t.project_id AND p.slug = %s AND t.slug = 'decision'",
                    (_OLD_DECISION, project))

    from mayinsa.migrations.post_deploy import MigrationContext
    from mayinsa.post_deploy import _connect

    with _connect() as conn:
        # a forward that did nothing must fail verify
        with pytest.raises(AssertionError, match="still as the old text"):
            reasons.verify(MigrationContext(conn))
        assert reasons.forward(MigrationContext(conn)).startswith("1 type description")
        reasons.verify(MigrationContext(conn))
        conn.rollback()


_OLD_PREFERENCE = ("How the user wants things done in this project (style, tools, process). "
                   "One rule per aspect; in force once the user states it.")
_OLD_CLAIMS = ("Standalone factual claims/numbers we have published (the drift-check target for "
               "find_claims).")


def test_the_data_stage_writes_exactly_what_the_presets_now_say():
    """Frozen texts in the migration, live texts in the presets: a project an earlier
    preset made ends up where a new one starts, and a seeded text only gains a sentence."""
    written_by_preset = {_OLD_PREFERENCE: ("default", "preference"),
                         _OLD_DECISION: ("default", "decision"),
                         _OLD_HARD: ("gtm", "hard-decisions"),
                         _OLD_CLAIMS: ("gtm", "claims")}
    assert {old for _, _, old, _ in reasons._REWRITES} >= set(written_by_preset)
    for slug, kind, old, new in reasons._REWRITES:
        if old in written_by_preset:
            name, type_slug = written_by_preset[old]
            t = presets.REGISTRY[name].type(type_slug)
            assert (slug, kind, new) == (type_slug, t.kind, t.description)
        else:  # seeded by a migration: kept word for word, the reason sentence added
            assert kind == "rule" and new.startswith(old + " Body: "), slug
    # no type of any preset sends agents to a deprecated tool
    for preset in presets.REGISTRY.values():
        for t in preset.types:
            assert not any(old in t.description for old in ("find_claims", "recall(",
                                                            "log_entry")), t.slug


def test_every_shipped_rule_type_asks_for_the_reason():
    for name, preset in presets.REGISTRY.items():
        for t in preset.types:
            if t.slug in ("preference", "decision", "hard-decisions"):
                assert "Body: " in t.description and "reason" in t.description, (name, t.slug)


def test_existing_rows_keep_their_provenance_when_the_pack_reads_them(project):
    """A row written before 0010 has no client: the tag leaves it out, never prints None."""
    r = _save(project, "decision", "Postgres is the hosted store.", metadata={"topic": "db"})
    with tx() as cur:
        cur.execute("UPDATE fg_memories SET client = NULL, origin = 'import' WHERE id = %s",
                    (r.id,))
    pack = render.context(service.context(project))
    assert f"\n{r.item} decision: Postgres is the hosted store. [import {saved_on(r.id)}]\n" in pack


def test_putting_a_rule_in_force_makes_it_the_users(project):
    """Only the user puts a rule in force, so a rule in force never reads as an agent's
    inference, however it was put in force (an update without an origin is the user's
    act, as a remember without one is)."""
    proposal = _save(project, "decision", "Postgres is the hosted store.",
                     metadata={"topic": "db"}, origin="agent")
    with identity.acting_as(identity.Caller(client="claude-code/2.0")):
        put = service.update(proposal.item, project=project, status="active")
    assert put.status.value == "updated", put.reason
    pack = render.context(service.context(project))
    assert (f"\n{proposal.item} decision: Postgres is the hosted store. "
            f"[user {saved_on(put.id)} via claude-code]\n") in pack
    # an agent saying so is still refused
    with identity.acting_as(_AGENT):
        other = _save(project, "decision", "Redis holds only rate limits.",
                      metadata={"topic": "redis"}, origin="agent")
        refused = service.update(other.item, project=project, status="active", origin="agent")
    assert refused.status.value == "rejected"


def test_the_tag_describes_the_version_not_a_restatement(project):
    """A restatement that writes no version (a dedup) changes nothing a tag says: agents
    re-save what they read, often without saying so, so a dedup can't vouch for a rule.
    Origin, date and client always describe one version."""
    rule = _save(project, "decision", "Postgres is the hosted store.", metadata={"topic": "db"})
    saved = fetch_one("SELECT recorded_at FROM fg_memories WHERE id = %s", (rule.id,))
    with tx() as cur:
        cur.execute("UPDATE fg_memories SET recorded_at = %s WHERE id = %s",
                    (saved["recorded_at"] - timedelta(days=200), rule.id))
    old = saved_on(rule.id)
    assert f"[user {old} via claude-code]" in render.context(service.context(project))
    with identity.acting_as(identity.Caller(client="other-agent/1.0")):
        again = service.remember(project=project, niche=None, type="decision",
                                 content="Postgres is the hosted store.", metadata={"topic": "db"})
    assert again.status.value == "deduped" and again.id == rule.id
    assert f"{rule.item} decision: Postgres is the hosted store. [user {old} via claude-code]" \
        in render.context(service.context(project))


def test_similar_items_in_a_write_result_carry_their_provenance(project):
    first = _save(project, "idea", "Offer a yearly plan at two months free for agencies.",
                  origin="agent")
    second = _save(project, "idea", "Offer agencies a yearly plan with two months free.")
    [similar] = second.similar
    assert similar.item == first.item and similar.origin == "agent"
    shown = render.remembered(second, project)
    assert (f"  {first.item} ({similar.similarity:.2f}): Offer a yearly plan at two months free "
            f"for agencies. [agent {saved_on(first.id)} via claude-code]") in shown


def test_an_agents_theory_never_reads_as_the_users_reason(project):
    """A rule's body is shown as its +why: an agent can't write it on a rule the user set,
    by restating it or by update, and history says who wrote each version."""
    rule = _save(project, "decision", "Postgres is the hosted store.", metadata={"topic": "db"})
    with identity.acting_as(_AGENT):
        restated = service.remember(project=project, niche=None, type="decision",
                                    origin="agent", content="Postgres is the hosted store.",
                                    metadata={"topic": "db"}, body="Probably chosen for pgvector.")
        updated = service.update(rule.item, project=project, origin="agent",
                                 body="Probably chosen for pgvector.")
    assert restated.status.value == updated.status.value == "rejected"
    assert "change its reason" in restated.reason
    assert "+why" not in render.context(service.context(project))
    # the user's own reason is theirs to add; history names who wrote what
    with identity.acting_as(identity.Caller(client="cli")):
        service.update(rule.item, project=project, origin="user", body="One database to back up.")
    history = render.get(service.get_items([rule.item], project=project, history=True))
    assert "History (oldest first):" in history
    assert ": Postgres is the hosted store. [user via claude-code]" in history
    assert ": Postgres is the hosted store. [user via cli]" in history
