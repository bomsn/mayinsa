"""The session-start pack: what a client's hook adds to an agent's context as a session
starts, after /clear and after compaction. It must fit what both clients keep of a hook's
output (Claude Code 10,000 characters; Codex 2,500 tokens of ceil(UTF-8 bytes / 4)), keep
the rules in force in the pack's order, name or count every rule it can't show, and never look
like JSON (a client drops output starting with { or [ that doesn't parse)."""

from __future__ import annotations

import re
from datetime import datetime, timezone

from mayinsa.core import pack, render, session_text
from mayinsa.models import MemoryItem
from mayinsa.names import BINDING_FILE, PROJECT_ENV

SAVED = datetime(2026, 11, 7, 12, 0, tzinfo=timezone.utc)
OPENING = session_text.session_opening("acme", f"/repo/{BINDING_FILE}", "startup")


def _rule(n: int, text: str, *, glob: bool = False) -> MemoryItem:
    return MemoryItem(id=f"v{n}{'g' if glob else ''}", item=f"global#{n}" if glob else f"#{n}",
                      type="preference" if glob else "decision", text=text,
                      niche="global" if glob else None, origin="user", saved_at=SAVED,
                      client="claude-code")


def _gathered(rules: list[MemoryItem], global_rules: list[MemoryItem] = ()) -> pack.Gathered:
    g = pack.Gathered(project={"slug": "acme"}, niche_path=None, type_filter=None, hint=None,
                      budget_tokens=0, is_global=False)
    g.pinned, g.global_pinned = list(rules), list(global_rules)
    g.types = [{"slug": "decision", "surfacing_policy": "always", "description": "A choice.",
                "count": len(rules), "kind": "rule", "subject_keys": ["topic"]}]
    return g


def _fit(g: pack.Gathered, **caps):
    limits = {"max_rules": 30, "max_chars": 6000, "global_max_rules": 15,
              "global_max_chars": 4000, **caps}
    return pack.fit_session(g, opening=OPENING, **limits)


def _every_rule_is_accounted_for(result, text: str, rules: list[MemoryItem],
                                 globals_: list[MemoryItem] = ()) -> None:
    """Shown in full, named by title, or in the count that sends the agent to context()."""
    shown, titled = [i.item for i in result.pinned], [t.item for t in result.titles]
    lines = text.splitlines()
    assert all(any(ln.startswith(f"{item} ") for ln in lines) for item in shown)
    assert all(f"{t.item}: {t.title}" in lines for t in result.titles)
    assert all(len(t.title) <= pack.SESSION_TITLES.each for t in result.titles)
    left = [r.item for r in [*rules, *globals_] if r.item not in {*shown, *titled}]
    assert len(shown) + len(titled) + len(left) == len(rules) + len(globals_)
    assert not set(shown) & set(titled)
    unnamed = result.meta.unnamed + result.meta.unnamed_global
    assert len(left) == unnamed
    more = f'{unnamed} more apply: call context(project="acme") before you start.'
    assert (more in lines) is bool(unnamed)


def test_a_pack_that_fits_is_the_configured_caps_word_for_word():
    rules = [_rule(i, f"Decision {i}: ship the beta on Friday.") for i in range(1, 6)]
    result, text = _fit(_gathered(rules, [_rule(1, "Plain words.", glob=True)]))
    assert [i.item for i in result.pinned] == ["#1", "#2", "#3", "#4", "#5", "global#1"]
    assert result.meta.held_back == 0
    assert text.startswith(OPENING + "\n" + render.PROVENANCE_LEGEND + "\n\nRules in force (6 shown). "
                           + render.IF_THEY_DISAGREE + ":\n")
    assert "#3 decision: Decision 3: ship the beta on Friday. [user 2026-11-07 via claude-code]" in text
    assert text.endswith("Types (kind, key, live entries; context() says what belongs in each): "
                         "decision (rule, key topic, 5)")


def test_a_rulebook_past_the_limit_fits_in_bytes_and_accounts_for_every_rule():
    # non-ASCII text: three bytes a character, so a character count would let it run over
    words = "日本語の規則: keep every figure exact and cite the source. "
    rules = [_rule(i, f"Rule {i} {words * 4}") for i in range(1, 61)]
    globals_ = [_rule(i, f"Global {i} {words * 2}", glob=True) for i in range(1, 16)]
    result, text = _fit(_gathered(rules, globals_))
    data = text.encode("utf-8")
    assert len(data) <= pack.SESSION_MAX_BYTES < 10_000
    assert -(-len(data) // 4) <= 2_500 and len(text) <= 10_000  # Codex and Claude Code
    _every_rule_is_accounted_for(result, text, rules, globals_)
    shown = [i.item for i in result.pinned]
    assert shown == [r.item for r in rules + globals_ if r.item in shown]  # the pack's order
    assert any(i.startswith("global#") for i in shown)  # scaled together: globals keep a share
    assert any(not i.startswith("global#") for i in shown)
    assert (f"Rules in force ({len(shown)} shown; {len(result.titles)} more by title below). "
            f"{render.IF_THEY_DISAGREE}:" in text)
    assert f"Also in force, by title ({len(result.titles)}). Before you start, read" in text


def test_the_configured_caps_still_bind_when_they_are_tighter_than_the_hook():
    rules = [_rule(i, f"Decision {i}.") for i in range(1, 9)]
    result, text = _fit(_gathered(rules), max_rules=3)
    assert [i.item for i in result.pinned] == ["#1", "#2", "#3"]
    assert [t.item for t in result.titles] == ["#4", "#5", "#6", "#7", "#8"]
    assert "\n#4: Decision 4.\n" in text and "more apply" not in text


def _fits(text: str) -> bool:
    return len(text.encode("utf-8")) + 1 <= pack.SESSION_MAX_BYTES  # with the hook's LF


def test_any_rulebook_size_shows_rules_and_counts_the_ones_it_cant_name():
    """Titles are bounded in bytes, then the rest are a count, so naming rules never takes
    the room of the ones shown, at any size of rulebook."""
    for n in (300, 1000, 1500, 5000):
        rules = [_rule(i, f"Rule {i}: keep every figure exact and cite the source.")
                 for i in range(1, n + 1)]
        globals_ = [_rule(i, f"Global {i}: answer in plain words.", glob=True)
                    for i in range(1, 26)]
        result, text = _fit(_gathered(rules, globals_))
        assert _fits(text) and "(cut here" not in text, n
        shown = [i.item for i in result.pinned]
        assert len(shown) >= 20, (n, len(shown))
        assert any(s.startswith("global#") for s in shown), n
        assert result.meta.held_back == n + 25 - len(shown)
        assert len(result.titles) >= 30, (n, len(result.titles))
        _every_rule_is_accounted_for(result, text, rules, globals_)


def test_neither_layer_takes_all_the_room_for_titles():
    """Every rule stays reachable by a call the pack names."""
    rules = [_rule(i, f"Decision {i}: " + "x" * 80) for i in range(1, 400)]
    globals_ = [_rule(i, f"Global {i}: " + "y" * 80, glob=True) for i in range(1, 201)]
    result, text = _fit(_gathered(rules, globals_))
    titled = [t.item for t in result.titles]
    assert len([t for t in titled if t.startswith("global#")]) >= 10
    assert len([t for t in titled if t.startswith("#")]) >= 10
    assert result.meta.unnamed > 0 and result.meta.unnamed_global > 0
    _every_rule_is_accounted_for(result, text, rules, globals_)


def test_a_raised_character_cap_still_shows_rules_and_keeps_the_global_share():
    """The hook's allowance is absolute, whatever PINNED_MAX_CHARS says."""
    rules = [_rule(i, f"Decision {i}: " + "ship it with care " * 6) for i in range(1, 46)]
    globals_ = [_rule(i, f"Global {i}: " + "plain words always " * 6, glob=True)
                for i in range(1, 26)]
    for max_chars in (6_000, 50_000, 200_000, 1_000_000):
        result, text = _fit(_gathered(rules, globals_), max_chars=max_chars, max_rules=100)
        assert _fits(text) and "(cut here" not in text
        shown = [i.item for i in result.pinned]
        projects = [s for s in shown if not s.startswith("global#")]
        globals_shown = [s for s in shown if s.startswith("global#")]
        assert len(projects) >= 8 and len(globals_shown) >= 5, (max_chars, shown)


def test_global_rules_take_the_room_the_projects_leave():
    """Forty percent is the global rules' share, not their ceiling."""
    globals_ = [_rule(i, f"Global {i}: " + "plain words always " * 7, glob=True)
                for i in range(1, 61)]
    result, text = _fit(_gathered([_rule(1, "Decision 1.")], globals_),
                        global_max_rules=100, global_max_chars=20_000)
    assert _fits(text)
    assert len(text.encode("utf-8")) > pack.SESSION_MAX_BYTES - 1_000  # the room is used
    assert len([i for i in result.pinned if i.item.startswith("global#")]) >= 30


def test_what_the_hook_prints_is_bounded_and_never_names_a_project_it_doesnt_know():
    from mayinsa.local import hook

    long_text = "No project is bound to C:\\x\n" + "y" * 12_000  # a crafted folder name
    out = hook.bounded(long_text)
    assert len(out.encode("utf-8")) + 1 <= pack.SESSION_MAX_BYTES
    assert out.endswith("context() shows the rest, every rule in force named)")
    assert 'project="' not in out
    assert hook.bounded("a\udc80b") == "a\\udc80b"  # a lone surrogate can't stop the write
    assert hook.shown("dir\x00name\nnext\udc80") == "dir\\x00name\\nnext\\udc80"


def test_a_rule_shown_whole_costs_no_title_and_a_title_takes_no_text():
    """The bytes a smaller set of full rules leaves go to more titles, not to waste."""
    long_ones = [_rule(i, "Decision " + "x" * 900) for i in range(1, 31)]
    many = [_rule(i, f"Decision {i} in a few words.") for i in range(31, 300)]
    result, text = _fit(_gathered([*long_ones, *many]))
    assert len(text.encode("utf-8")) > pack.SESSION_MAX_BYTES - 200
    _every_rule_is_accounted_for(result, text, [*long_ones, *many])


def test_an_event_that_breaks_the_parser_is_no_event_at_once():
    import io

    from mayinsa.local import hook

    for data in (b"[" * 200_000, b'{"a":' * 200_000, b"\xff\xfe\x00"):
        assert hook.event_from(io.BytesIO(data)) == {}
    assert hook.event_from(None) == {}
    event = b'{"source": "clear", "cwd": "/w"}'
    assert hook.event_from(io.BytesIO(event)) == {"source": "clear", "cwd": "/w"}


def test_a_giant_folder_path_is_clipped_and_the_pack_still_fits_whole():
    opening = session_text.session_opening("acme", "/repo/" + "日本" * 3000, "startup")
    rules = [_rule(i, f"Decision {i}.") for i in range(1, 5)]
    result, text = pack.fit_session(_gathered(rules), opening=opening, max_rules=30,
                                    max_chars=6000, global_max_rules=15, global_max_chars=4000)
    assert _fits(text) and "(cut here" not in text and len(result.pinned) == 4
    first = text.split("\n", 1)[0]
    assert len(first.encode("utf-8")) < session_text.SESSION_PATH_BYTES + 500


def test_past_every_cap_the_text_is_cut_at_a_line_and_says_so():
    # a project name past the limit (no store makes one): the
    # cut is the last resort, the first line kept (clipped) so the output still starts
    # with a letter, the closing line naming where the rest is
    slug = "p" * 5000
    rules = [_rule(i, f"Decision {i}.") for i in range(1, 5)]
    g = _gathered(rules)
    g.project = {"slug": slug}
    opening = session_text.session_opening(slug, PROJECT_ENV, "startup")
    _, text = pack.fit_session(g, opening=opening, max_rules=30, max_chars=6000,
                               global_max_rules=15, global_max_chars=4000)
    assert _fits(text) and text[:1].isalpha()
    assert text.endswith(f'(cut here to fit what a session-start hook may print; context('
                         f'project="{render.clip(slug, 80)}") shows the rest, every rule in '
                         "force named)")
    assert session_text.session_cut("a\nb", None, 500).endswith("context() shows the rest, every "
                                                          "rule in force named)")


def test_cutting_keeps_whole_lines_within_any_limit():
    text = "first line\n" + "\n".join(f"line {i} é" for i in range(100))
    for limit in (300, 1000, 3000):
        cut = session_text.session_cut(text, "acme", limit)
        assert len(cut.encode("utf-8")) <= limit
        kept = cut.split("\n")[:-1]
        assert kept == text.split("\n")[:len(kept)]
    # a project slug past any limit is clipped in the closing line
    assert len(session_text.session_cut(text, "p" * 20_000, 1000).encode("utf-8")) <= 1000


def test_child_pin_lines_are_bounded():
    """Child niches with rules of their own are named within bounds, so long
    names never push the held-rules note out of the pack."""
    g = _gathered([_rule(i, f"Decision {i}.") for i in range(1, 61)])
    g.child_pins = [{"slug": f"area-{i}-" + "n" * 900, "pins": 3} for i in range(10)]
    result, text = _fit(g)
    hint = next(h for h in result.catalog.hints if h.startswith("Areas with rules"))
    assert len(hint.encode("utf-8")) < render.SESSION_LIST_BYTES + 200
    assert re.search(r", and \d+ more\. Pass area=", hint)
    assert len(result.titles) == 30 and result.meta.unnamed == 0  # the other rules keep theirs


def test_catalog_lines_stop_and_count_the_rest():
    g = _gathered([_rule(1, "Decision 1.")])
    g.types = [{"slug": f"type-{i}-日本", "surfacing_policy": "on_query", "description": "",
                "count": i, "kind": "note", "subject_keys": []} for i in range(300)]
    _, text = _fit(g)
    line = next(x for x in text.splitlines() if x.startswith("Types ("))
    assert len(line.encode("utf-8")) < render.SESSION_LIST_BYTES + 200
    assert re.search(r"; and \d+ more$", line)


def test_every_opening_reads_as_text_not_json():
    for source in ("startup", "resume", "clear", "compact", "fork", None, "new-source"):
        for line in (session_text.session_opening("acme", PROJECT_ENV, source),
                     session_text.session_unbound("/work", source)):
            assert line[:1].isalpha(), line
    assert "again after the conversation was compacted" in session_text.session_opening(
        "acme", PROJECT_ENV, "compact")
    assert "again after /clear" in session_text.session_opening("acme", PROJECT_ENV, "clear")
    assert "at the start of this session" in session_text.session_opening("acme", PROJECT_ENV,
                                                                    "something-new")


def test_a_server_name_with_line_breaks_stays_on_the_first_line():
    opening = session_text.session_opening("acme", PROJECT_ENV, "startup", server="alt\r\nname")
    assert "\r" not in opening and "\n" not in opening
