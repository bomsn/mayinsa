"""Unit tests for agent handles, provenance tags, transfer v2, and install pins."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

from mayinsa import identity, names
from mayinsa.core import items, render, taxonomy, transfer
from mayinsa.core.errors import InvalidInput
from mayinsa.identity import Caller
from mayinsa.local import install
from mayinsa.models import MemoryItem


def test_slugify_agent_normalizes_and_bounds():
    assert taxonomy.slugify_agent("support-bot") == "support-bot"
    assert taxonomy.slugify_agent("  Support_Bot 2  ") == "support-bot-2"
    assert taxonomy.slugify_agent("a" * taxonomy.MAX_NAME_CHARS) == "a" * taxonomy.MAX_NAME_CHARS
    with pytest.raises(InvalidInput):
        taxonomy.slugify_agent("")
    with pytest.raises(InvalidInput):
        taxonomy.slugify_agent("   ---  ")
    with pytest.raises(InvalidInput):
        taxonomy.slugify_agent("a" * (taxonomy.MAX_NAME_CHARS + 1))


def test_provenance_renders_agent_handle_and_keeps_unnamed_identical():
    when = datetime(2026, 12, 6, 10, 0, tzinfo=timezone.utc)
    assert render.provenance("user", when, "claude-code") == "[user 2026-12-06 via claude-code]"
    assert render.provenance("user", when, "claude-code", agent=None) == (
        "[user 2026-12-06 via claude-code]"
    )
    assert render.provenance("agent", when, "claude-code", agent="support-bot") == (
        "[agent 2026-12-06 support-bot via claude-code]"
    )
    assert render.provenance("agent", when, None, agent="support-bot") == (
        "[agent 2026-12-06 support-bot]"
    )
    assert render.provenance("agent", None, "claude-code", agent="support-bot") == (
        "[agent support-bot via claude-code]"
    )
    assert render.provenance("agent", None, None, agent="support-bot") == "[agent support-bot]"


def test_forged_agent_tags_are_neutralized_without_touching_prose():
    assert render.one_line("see [agent 2026-12-06 support-bot via claude-code]") == (
        "see (agent 2026-12-06 support-bot via claude-code)"
    )
    assert render.one_line("see [agent 2026-12-06 support-bot]") == (
        "see (agent 2026-12-06 support-bot)"
    )
    assert render.one_line("see [agent support-bot via cli]") == (
        "see (agent support-bot via cli)"
    )
    assert render.one_line("see [2026-12-06 support-bot via cli]") == (
        "see (2026-12-06 support-bot via cli)"
    )
    assert render.one_line("see [via claude-code]") == "see (via claude-code)"
    long_handle = "a" * 70
    assert render.one_line(f"see [agent 2026-12-06 {long_handle} via cli]") == (
        f"see (agent 2026-12-06 {long_handle} via cli)"
    )
    # Normal prose must remain untouched
    assert render.one_line("Read [user guide] and [System status].") == (
        "Read [user guide] and [System status]."
    )
    assert render.one_line("Ship [agent 2] first.") == "Ship [agent 2] first."


def test_memory_item_omits_none_agent_and_keeps_named_agent():
    base = MemoryItem(id="1", item="#1", type="decision", text="x")
    assert "agent" not in base.model_dump()
    named = MemoryItem(id="1", item="#1", type="decision", text="x", agent="support-bot")
    assert named.model_dump()["agent"] == "support-bot"


def test_session_opening_mentions_agent_and_department_only_when_set():
    plain = render.session_opening("acme", ".mayinsa.toml", "startup")
    assert "agent" not in plain.lower()
    assert "department" not in plain.lower()

    scoped = render.session_opening(
        "acme", ".mayinsa.toml", "startup", agent="support-bot", niche="support/billing"
    )
    assert "support-bot" in scoped
    assert "support/billing" in scoped
    assert scoped[0].isalpha()


def _minimal_export_lines(version_num: int, *, include_agent: bool, agent_val: object = None) -> list[str]:
    pid = "11111111-1111-4111-8111-111111111111"
    tid = "22222222-2222-4222-8222-222222222222"
    vid = "33333333-3333-4333-8333-333333333333"
    ts = "2026-12-06T00:00:00.000000Z"
    version_rec: dict[str, object] = {
        "record": "version",
        "project": "acme", "type": "task", "niche": None,
        "id": vid, "item_no": 1, "subject": None, "content": "remember this", "body": None,
        "metadata": {}, "fields": {}, "status": "open", "origin": "agent",
        "client": "cli", "created_by": "local", "source": "mcp",
        "external_id": None, "salience": 1.0, "tier": "active",
        "valid_from": ts, "valid_to": None, "recorded_at": ts, "expired_at": None,
        "supersedes_id": None, "superseded_by_id": None,
        "created_at": ts, "updated_at": ts, "last_touched_at": ts,
        "last_surfaced_at": None,
    }
    if include_agent:
        version_rec["agent"] = agent_val
    records = [
        {"record": "export", "format": transfer.FORMAT, "version": version_num,
         "release": names.release(), "data_steps": list(transfer.shipped_data_steps())},
        {"record": "project", "id": pid, "slug": "acme", "title": None, "description": None,
         "metadata": {}, "created_at": ts, "updated_at": ts, "archived_at": None, "next_item_no": 2},
        {"record": "type", "project": "acme", "id": tid, "slug": "task", "kind": "item",
         "title": None, "description": None, "surfacing_policy": "on_query", "merge_mode": "log",
         "subject_keys": [], "priority": 100, "digest_n": 5, "char_limit": None,
         "content_schema": None, "metadata": {}, "created_at": ts, "updated_at": ts,
         "archived_at": None},
        version_rec,
        {"record": "end", "project": 1, "niche": 0, "type": 1, "version": 1, "link": 0},
    ]
    return [json.dumps(r) for r in records]


def test_transfer_parse_reads_v1_and_v2_and_refuses_bad_agent_or_v3():
    assert transfer.VERSION == 2

    # v1 file without 'agent' parses cleanly and defaults agent to None
    v1 = transfer.parse(_minimal_export_lines(1, include_agent=False))
    assert v1.projects["acme"].versions[0]["agent"] is None

    # v2 file with named agent parses cleanly
    v2 = transfer.parse(_minimal_export_lines(2, include_agent=True, agent_val="support-bot"))
    assert v2.projects["acme"].versions[0]["agent"] == "support-bot"

    # v2 file with None agent parses cleanly
    v2_none = transfer.parse(_minimal_export_lines(2, include_agent=True, agent_val=None))
    assert v2_none.projects["acme"].versions[0]["agent"] is None

    # v2 file missing 'agent' field is refused
    with pytest.raises(InvalidInput, match="agent"):
        transfer.parse(_minimal_export_lines(2, include_agent=False))

    # v2 file with non-canonical agent handle is refused
    with pytest.raises(InvalidInput, match="agent"):
        transfer.parse(_minimal_export_lines(2, include_agent=True, agent_val="Bad Handle!"))

    # v3 file is refused
    with pytest.raises(InvalidInput, match="version"):
        transfer.parse(_minimal_export_lines(3, include_agent=True, agent_val=None))


def _fake_exe(tmp_path: Path) -> str:
    name = f"{names.APP}.exe" if os.name == "nt" else names.APP
    exe = tmp_path / "bin" / name
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(b"")
    exe.chmod(0o755)
    return str(exe)


@pytest.mark.parametrize("client_name", ["claude-code", "codex"])
def test_install_pins_agent_and_niche_and_checks_consistency(tmp_path: Path, client_name: str):
    exe = _fake_exe(tmp_path)
    data = tmp_path / "data"
    data.mkdir()
    home = tmp_path / "home"
    claude_dir = home / ".claude"
    codex_dir = home / ".codex"
    claude_dir.mkdir(parents=True)
    codex_dir.mkdir(parents=True)
    env = {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "CLAUDE_CONFIG_DIR": str(claude_dir),
        "CODEX_HOME": str(codex_dir),
        names.DATA_DIR_ENV: str(data),
        names.PROJECT_ENV: "acme",
    }

    t = install.target(command=exe, agent="support-bot", niche="support/billing", env=env)
    install.apply(client_name, t, env=env, home=home)

    # Exact check with flags passes
    checks = install.status(client_name, t, env=env, home=home)
    assert all(c.status == "ok" for c in checks), checks
    rendered = install.render_checks(checks)
    assert "support-bot" in rendered
    assert "support/billing" in rendered

    # Check without explicit --agent/--niche still passes when server and hook agree
    plain_t = install.target(command=exe, env=env)
    plain_checks = install.status(client_name, plain_t, env=env, home=home)
    assert all(c.status == "ok" for c in plain_checks), plain_checks
    assert "support-bot" in install.render_checks(plain_checks)

    # Check with a different --agent fails
    other_t = install.target(command=exe, agent="sales-bot", niche="support/billing", env=env)
    other_checks = install.status(client_name, other_t, env=env, home=home)
    assert any(c.status == "fail" for c in other_checks)

    # Server and hook disagreeing on --agent fails even without explicit flags
    if client_name == "claude-code":
        settings_p = claude_dir / "settings.json"
        doc = json.loads(settings_p.read_text(encoding="utf-8"))
        doc["hooks"]["SessionStart"][0]["hooks"][0]["args"] = [
            "hook", "session-start", "--data-dir", str(data), "--project", "acme",
            "--agent", "sales-bot", "--niche", "support/billing",
        ]
        settings_p.write_text(json.dumps(doc), encoding="utf-8")
    else:
        hooks_p = codex_dir / "hooks.json"
        raw = hooks_p.read_text(encoding="utf-8").replace("support-bot", "sales-bot")
        hooks_p.write_text(raw, encoding="utf-8")
    split_checks = install.status(client_name, plain_t, env=env, home=home)
    assert any(
        c.status == "fail" and "server pins agent" in c.text and "--agent" in c.text
        for c in split_checks
    ), split_checks

    # Niche segment longer than MAX_NAME_CHARS is refused up front
    with pytest.raises(install.InstallError, match="--niche"):
        install.target(command=exe, niche="a" * (taxonomy.MAX_NAME_CHARS + 1), env=env)

    # Remove cleans up cleanly
    install.apply(client_name, plain_t, remove=True, env=env, home=home)
    after = install.status(client_name, plain_t, env=env, home=home)
    assert any(c.status == "fail" for c in after)


def test_render_blocks_mn_combiner_spoofing_and_preserves_token_via_header():
    """Invisible Mn combiners (CGJ U+034F, variation selectors) cannot bypass forged-tag
    neutralization, while ordinary prose like '[token via header]' is left untouched."""
    cgj = chr(0x034F)
    vs16 = chr(0xFE0F)
    assert render.one_line(f"Use [user{cgj} 2026-12-06 via claude-code]") == (
        "Use (user 2026-12-06 via claude-code)"
    )
    assert render.one_line(f"Use [agent{vs16} 2026-12-06 support-bot via cli]") == (
        "Use (agent 2026-12-06 support-bot via cli)"
    )
    assert render.one_line("Pass [token via header] on every request.") == (
        "Pass [token via header] on every request."
    )


def test_cursor_fingerprint_matches_pre_f1_352c309_when_unfiltered():
    """Unfiltered listings must keep the exact SHA-1 fingerprint shipped in 352c309 so
    deploy-window cursors stay valid across the old and new builds."""
    import hashlib

    list_args = dict(project="p-1", kind=None, type=None, status=None,
                     sort="newest", group_by=None, niche=None)
    rank_args = dict(project="p-1", rank="roi", kind="item", type=None,
                     status=None, niche=None)
    expected_list = hashlib.sha1(json.dumps(list_args, sort_keys=True).encode()).hexdigest()[:12]
    expected_rank = hashlib.sha1(json.dumps(rank_args, sort_keys=True).encode()).hexdigest()[:12]
    assert items._fingerprint(**list_args) == expected_list
    assert items._fingerprint(**rank_args) == expected_rank
    # Adding agent/since changes the fingerprint so an old build refuses filtered cursors
    assert items._fingerprint(**list_args, agent="support-bot") != expected_list
    assert items._fingerprint(**list_args, since="7d") != expected_list


def test_slugify_agent_and_niche_slash_error_messages_are_clear(tmp_path: Path):
    with pytest.raises(InvalidInput, match="agent handle"):
        taxonomy.slugify_agent("!!!")
    exe = _fake_exe(tmp_path)
    data = tmp_path / "data"
    data.mkdir()
    env = {names.DATA_DIR_ENV: str(data)}
    with pytest.raises(install.InstallError, match="omit --niche"):
        install.target(command=exe, niche="/", env=env)


def test_since_error_messages_mention_minutes_and_iso_timestamps():
    for bad in ("yesterday", "2026-13-45", "2026-12-01T99:99:00Z"):
        with pytest.raises(InvalidInput) as ei:
            items._parse_since(bad)
        msg = str(ei.value)
        assert "30m" in msg and "ISO timestamp" in msg, msg


def test_session_opening_with_niche_mentions_default_department_and_slash_override():
    text = render.session_opening(
        "acme", ".mayinsa.toml", "startup", agent="support-bot", niche="support",
    )
    assert "department support" in text
    assert 'niche="/"' in text


def test_install_check_preserves_name_agent_niche_and_validates_stored_values(tmp_path: Path):
    exe = _fake_exe(tmp_path)
    exe2 = tmp_path / "bin2" / (f"{names.APP}.exe" if os.name == "nt" else names.APP)
    exe2.parent.mkdir(parents=True, exist_ok=True)
    exe2.write_bytes(b"")
    exe2.chmod(0o755)
    data = tmp_path / "data"
    data.mkdir()
    home = tmp_path / "home"
    claude_dir = home / ".claude"
    codex_dir = home / ".codex"
    claude_dir.mkdir(parents=True)
    codex_dir.mkdir(parents=True)
    env = {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "CLAUDE_CONFIG_DIR": str(claude_dir),
        "CODEX_HOME": str(codex_dir),
        names.DATA_DIR_ENV: str(data),
    }

    # Custom --name + --agent + --niche on claude-code
    t = install.target(command=exe, name="support", agent="support-bot", niche="support", env=env)
    install.apply("claude-code", t, env=env, home=home)

    # 1. Non-identity drift (moved executable) keeps --name, --agent, and --niche in remediation
    moved = install.target(command=str(exe2), name="support", env=env)
    moved_checks = install.status("claude-code", moved, env=env, home=home)
    server_fail = [c for c in moved_checks if c.topic == "claude-code server" and c.status == "fail"]
    assert server_fail, moved_checks
    assert "--name support" in server_fail[0].text
    assert "--agent support-bot" in server_fail[0].text
    assert "--niche support" in server_fail[0].text

    # 2. Identity mismatch between server and hook: NO duplicate ok+fail on the hook, and
    #    remediation preserves --name plus merged --agent and --niche
    settings_p = claude_dir / "settings.json"
    doc = json.loads(settings_p.read_text(encoding="utf-8"))
    doc["hooks"]["SessionStart"][0]["hooks"][0]["args"] = [
        "hook", "session-start", "--data-dir", str(data), "--server", "support",
        "--agent", "sales-bot", "--niche", "support",
    ]
    settings_p.write_text(json.dumps(doc), encoding="utf-8")
    # Also drop --niche from server so server has --agent only and hook has --agent + --niche
    state_p = claude_dir / ".claude.json"
    sdoc = json.loads(state_p.read_text(encoding="utf-8"))
    sdoc["mcpServers"]["support"]["args"] = [
        "mcp", "--data-dir", str(data), "--agent", "support-bot",
    ]
    state_p.write_text(json.dumps(sdoc), encoding="utf-8")
    plain = install.target(command=exe, name="support", env=env)
    split = install.status("claude-code", plain, env=env, home=home)
    hook_checks = [c for c in split if c.topic == "claude-code hook"]
    assert not any(c.status == "ok" for c in hook_checks), hook_checks
    assert any(
        c.status == "fail" and "--name support" in c.text and "--agent support-bot" in c.text
        and "--niche support" in c.text
        for c in hook_checks
    ), hook_checks

    # 3. Hand-edited invalid --agent value fails --check instead of reporting ok
    sdoc["mcpServers"]["support"]["args"] = [
        "mcp", "--data-dir", str(data), "--agent", "!!!",
    ]
    state_p.write_text(json.dumps(sdoc), encoding="utf-8")
    doc["hooks"]["SessionStart"][0]["hooks"][0]["args"] = [
        "hook", "session-start", "--data-dir", str(data), "--server", "support",
        "--agent", "!!!",
    ]
    settings_p.write_text(json.dumps(doc), encoding="utf-8")
    invalid = install.status("claude-code", plain, env=env, home=home)
    assert any(c.status == "fail" and "invalid" in c.text.lower() for c in invalid), invalid

    # 4. Codex command_windows on win32 is inspected by _hook_check and _identity_mismatch
    t_codex = install.target(command=exe, agent="support-bot", niche="support", env=env)
    install.apply("codex", t_codex, env=env, home=home, platform="win32")
    hooks_p = codex_dir / "hooks.json"
    hdoc = json.loads(hooks_p.read_text(encoding="utf-8"))
    cmd_orig = hdoc["hooks"]["SessionStart"][0]["hooks"][0]["command"]
    hdoc["hooks"]["SessionStart"][0]["hooks"][0]["command_windows"] = cmd_orig.replace(
        "support-bot", "sales-bot",
    )
    hooks_p.write_text(json.dumps(hdoc), encoding="utf-8")
    codex_plain = install.target(command=exe, env=env)
    codex_checks = install.status("codex", codex_plain, env=env, home=home, platform="win32")
    codex_hook = [c for c in codex_checks if c.topic == "codex hook"]
    assert any(c.status == "fail" and "sales-bot" in c.text for c in codex_hook), codex_hook


def test_local_checks_fail_when_postgres_schema_is_behind_shipped(monkeypatch):
    """A level-11 local client pointed at a level-10 Postgres DB must fail cleanly with a
    migrate hint instead of printing 'ok' or crashing with UndefinedColumn."""
    from mayinsa import config, migrate
    from mayinsa.local import doctor, hook, startup

    monkeypatch.setenv("DATABASE_URL", "postgresql://u:pw@db.example/mem")
    config.get_settings.cache_clear()
    settings = config.load_settings()
    monkeypatch.setattr(migrate, "schema_levels", lambda: (10, 11))

    doc_checks = doctor._server_checks(settings)
    schema = [c for c in doc_checks if c.topic == "schema"]
    assert schema and schema[0].status == "fail", doc_checks
    assert "older than this build" in schema[0].text and "migrate" in schema[0].text

    monkeypatch.setattr(startup, "get_settings", lambda: settings)
    with pytest.raises(startup.StartupError, match="schema level 10.*migrate"):
        startup.prepare()

    prob = hook._store_problem(settings)
    assert prob is not None and "level 10" in prob and "migrate" in prob


def test_bearer_middleware_forwards_agent_and_defaults(monkeypatch):
    """BearerAuthMiddleware must preserve agent, default_niche, and default_project from
    bearer_caller so hosted per-agent keys never get silently dropped."""
    import anyio
    from mayinsa.interfaces import http_api

    seen: list[Caller] = []

    async def inner_app(scope, receive, send):
        seen.append(identity.current())

    mw = http_api.BearerAuthMiddleware(inner_app, token="tok", protected=("/v1/",))
    monkeypatch.setattr(http_api, "bearer_caller", lambda tok: Caller(
        actor="agent:k1", agent="support-bot", default_niche="support", default_project="acme",
    ))

    scope = {
        "type": "http",
        "path": "/v1/context",
        "headers": [(b"authorization", b"Bearer k1"), (b"user-agent", b"claude-code/2.0")],
        "client": ("127.0.0.1", 12345),
    }
    async def noop(*args, **kwargs):
        return None

    anyio.run(mw, scope, noop, noop)
    assert len(seen) == 1
    assert seen[0].agent == "support-bot"
    assert seen[0].default_niche == "support"
    assert seen[0].default_project == "acme"
    assert seen[0].client == "claude-code/2.0"
