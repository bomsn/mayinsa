"""Settings precedence: a server's environment over its own .env; a local client's
config.env over the environment; an empty value is missing; no other file is read."""

from __future__ import annotations

import pytest

from mayinsa import names
from mayinsa.config import _Resolver, load_settings


def _write(path, lines: dict[str, str]) -> None:
    path.write_text("\n".join(f"{k}={v}" for k, v in lines.items()), encoding="utf-8")


def test_a_servers_environment_wins_over_its_own_file(tmp_path, monkeypatch):
    own = tmp_path / "own.env"
    _write(own, {"DOMAIN": "own.example", "DATABASE_URL": ""})  # empty => missing
    monkeypatch.setenv("ENV_FILE", str(own))
    monkeypatch.setenv("DOMAIN", "real.example")
    monkeypatch.delenv("DATABASE_URL", raising=False)

    r = _Resolver()
    assert r.get("DOMAIN") == "real.example"
    assert r.get("DATABASE_URL", "default") == "default"
    monkeypatch.delenv("DOMAIN")
    assert _Resolver().get("DOMAIN") == "own.example"


def test_settings_carry_no_product_prefix(tmp_path, monkeypatch):
    """A standalone service's own settings file names its settings plainly; a prefixed
    key from before the rename is not read (deploy.sh renames a server's .env)."""
    own = tmp_path / "own.env"
    _write(own, {"PINNED_MAX_RULES": "12", "FG_PINNED_MAX_CHARS": "99"})
    monkeypatch.setenv("ENV_FILE", str(own))
    s = load_settings()
    assert (s.pinned_max_rules, s.pinned_max_chars) == (12, 6000)


def test_no_other_settings_file_is_ever_read(tmp_path, monkeypatch):
    """The service is standalone: no parent or co-hosted product's .env, however named
    (unprefixed, another product's DATABASE_URL or JWT_SECRET would be read as ours)."""
    other = tmp_path / "other.env"
    _write(other, {"DOMAIN": "other.example"})
    own = tmp_path / "own.env"
    _write(own, {"PARENT_ENV_PATH": str(other), "FG_PARENT_ENV_PATH": str(other)})
    monkeypatch.setenv("ENV_FILE", str(own))
    monkeypatch.setenv("FG_PARENT_ENV_PATH", str(other))
    monkeypatch.delenv("DOMAIN", raising=False)
    assert load_settings().domain == "localhost"


def _local_settings(monkeypatch, data_dir):
    from mayinsa import config

    monkeypatch.setattr(config, "_local_mode", True)
    monkeypatch.setenv(names.DATA_DIR_ENV, str(data_dir))
    for key in ("ENV_FILE", "DATABASE_URL"):
        monkeypatch.delenv(key, raising=False)
    return load_settings()


def test_a_store_url_of_another_kind_is_refused_and_a_keyword_dsn_is_not(tmp_path, monkeypatch):
    from mayinsa.config import SettingsError

    monkeypatch.setenv("ENV_FILE", str(tmp_path / "none.env"))
    monkeypatch.setenv("DATABASE_URL", "mysql://u:secret-pw@h/x")
    with pytest.raises(SettingsError) as said:
        load_settings()
    assert "names a mysql database" in str(said.value) and "secret-pw" not in str(said.value)
    # libpq's keyword form, with :// inside a value: Postgres's own, and never repeated back
    dsn = "host=h dbname=db user=u password=x://y"
    monkeypatch.setenv("DATABASE_URL", dsn)
    assert load_settings().database_url == dsn
    for url in ("postgresql://u@h/db", "POSTGRES://u@h/db", "sqlite:///C:/x.db"):
        monkeypatch.setenv("DATABASE_URL", url)
        assert load_settings().database_url == url
    monkeypatch.setenv("DATABASE_URL", "sqlite://x.db")  # two slashes: never Postgres's
    with pytest.raises(SettingsError, match="three slashes"):
        load_settings()
    # a local client hears the way out when a shell's DATABASE_URL is the cause
    from mayinsa import config

    data = tmp_path / "data"
    monkeypatch.setattr(config, "_local_mode", True)
    monkeypatch.setenv(names.DATA_DIR_ENV, str(data))
    monkeypatch.setenv("DATABASE_URL", "mysql://u:pw@h/app")
    with pytest.raises(SettingsError) as said:
        load_settings()
    assert (f"name the memory store in {data / names.CONFIG_FILE} (that file wins over the "
            "environment), or unset DATABASE_URL") in str(said.value)


def test_a_setting_that_cant_be_used_is_said_never_silently_dropped(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    _write(data / "config.env", {"LOCK_TIMEOUT_MS": "abc", "DATABSE_URL": "sqlite:///x.db",
                                 names.PROJECT_ENV: "my-app", "CALL_LOG": "maybe",
                                 "PINNED_MAX_RULES": "12"})
    s = _local_settings(monkeypatch, data)
    assert (s.lock_timeout_ms, s.call_log, s.pinned_max_rules) == (10000, False, 12)
    said = "\n".join(s.problems)
    assert "LOCK_TIMEOUT_MS='abc'" in said and "not a whole number; using the default, 10000" in said
    assert "CALL_LOG='maybe'" in said and "reading it as off" in said
    assert "DATABSE_URL in" in said and "is not a setting (a misspelling?)" in said
    assert f"{names.PROJECT_ENV} in" in said and "read only from the environment" in said
    assert len(s.problems) == 4  # PINNED_MAX_RULES is fine and not mentioned


def test_a_local_client_never_reads_the_folder_it_works_in(tmp_path, monkeypatch):
    """The folder an agent works in is the user's own project: its .env names THEIR
    application's database, which a local client must never migrate or write."""
    work = tmp_path / "users-app"
    work.mkdir()
    _write(work / ".env", {"DATABASE_URL": "postgresql://app:pw@prod-db/app",
                           "DOMAIN": "app.example"})
    monkeypatch.chdir(work)
    data = tmp_path / "data"
    s = _local_settings(monkeypatch, data)
    assert s.local and s.data_dir == str(data)
    assert s.database_url == "sqlite:///" + (data / "memory.db").as_posix()
    assert s.own_env_path == str(data / "config.env")
    assert s.domain == "localhost"
    # a server process still reads its folder's .env, as deploys and docs expect
    monkeypatch.setattr("mayinsa.config._local_mode", False)
    assert load_settings().database_url == "postgresql://app:pw@prod-db/app"


def test_a_local_client_reads_its_settings_from_the_data_dir(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    _write(data / "config.env", {"DATABASE_URL": "postgresql://team/shared",
                                 "PINNED_MAX_RULES": "12"})
    s = _local_settings(monkeypatch, data)
    assert (s.database_url, s.pinned_max_rules) == ("postgresql://team/shared", 12)
    assert s.database_source == f"DATABASE_URL from {data / 'config.env'}"
    # an ENV_FILE in the shell is a server's setting: a local client's file stays its own
    monkeypatch.setenv("ENV_FILE", str(tmp_path / "elsewhere.env"))
    assert load_settings().own_env_path == str(data / "config.env")


def test_a_local_clients_own_file_wins_over_the_shell(tmp_path, monkeypatch):
    """Unprefixed names in a shell are often other programs' (a dev shell's DATABASE_URL
    is its application's): what the data folder's config.env names wins, and the
    environment fills only what it leaves out, with where each came from known."""
    data = tmp_path / "data"
    s = _local_settings(monkeypatch, data)
    assert s.database_source == "the data folder's own"
    monkeypatch.setenv("DATABASE_URL", "postgresql://app:pw@db/app")
    monkeypatch.setenv("PINNED_MAX_RULES", "9")
    s = load_settings()
    assert (s.database_url, s.database_source, s.store_from_environment) == (
        "postgresql://app:pw@db/app", "DATABASE_URL from the process environment", True)
    assert s.pinned_max_rules == 9
    data.mkdir()
    mem_url = "sqlite:///" + (tmp_path / "mem" / "memory.db").as_posix()
    _write(data / "config.env", {"DATABASE_URL": mem_url,
                                 "PINNED_MAX_RULES": ""})  # empty: names nothing
    s = load_settings()
    assert (s.database_url, s.database_source, s.store_from_environment) == (
        mem_url, f"DATABASE_URL from {data / 'config.env'}", False)
    assert s.pinned_max_rules == 9
    # a relative file is the data folder's: a client starts in the agent's folder, where it
    # would be another, empty store for every folder
    _write(data / "config.env", {"DATABASE_URL": "sqlite:///elsewhere.db"})
    assert load_settings().database_url == "sqlite:///" + (data / "elsewhere.db").as_posix()
    # a server process reads its environment first, as it always did
    monkeypatch.setattr("mayinsa.config._local_mode", False)
    monkeypatch.setenv("ENV_FILE", str(data / "config.env"))
    assert load_settings().database_url == "postgresql://app:pw@db/app"


def test_a_settings_file_reads_as_windows_editors_write_it(tmp_path, monkeypatch):
    """UTF-8 with a BOM (Set-Content -Encoding UTF8) keeps its first setting; UTF-16
    (PowerShell 5.1's `>`) reads; anything else is refused in words, naming the file."""
    from mayinsa.config import SettingsError

    data = tmp_path / "data"
    data.mkdir()
    config_env = data / "config.env"
    bom_url = "sqlite:///" + (tmp_path / "bom" / "m.db").as_posix()
    u16_url = "sqlite:///" + (tmp_path / "u16" / "m.db").as_posix()
    config_env.write_bytes(f"DATABASE_URL={bom_url}\n".encode("utf-8-sig"))
    assert _local_settings(monkeypatch, data).database_url == bom_url
    config_env.write_bytes(f"DATABASE_URL={u16_url}\r\n".encode("utf-16"))
    assert load_settings().database_url == u16_url
    config_env.write_bytes(b"PINNED_MAX_RULES=7\nNOTE=caf\xe9\n")
    with pytest.raises(SettingsError, match=r"config\.env is not UTF-8 text .* save it as UTF-8"):
        load_settings()


def test_a_sqlite_url_that_names_no_file_is_refused_in_words(tmp_path, monkeypatch):
    """Every process must open the same file: an in-memory or URI database is private to
    one connection, and used to reach the store as a bare ValueError (a traceback in
    doctor and install)."""
    from mayinsa.config import SettingsError

    for url in ("sqlite:///:memory:", "sqlite:///file:x.db?mode=memory"):
        (tmp_path / "config.env").write_text(f"DATABASE_URL={url}\n")
        with pytest.raises(SettingsError, match="names no database file"):
            _local_settings(monkeypatch, tmp_path)


def test_a_settings_file_this_user_cant_read_is_said_in_words(tmp_path, monkeypatch):
    """An unreadable home or data folder (another user's, a broken ACL) used to end every
    local command and doctor in a PermissionError traceback."""
    from pathlib import Path

    from mayinsa.config import SettingsError

    data = tmp_path / "data"
    data.mkdir()
    config_env = data / "config.env"
    config_env.write_text("PINNED_MAX_RULES=7\n")
    real_read = Path.read_bytes

    def denied(self):  # the OS refusing this one file, as it would for an unreadable one
        if self == config_env:
            raise PermissionError(13, "Permission denied", str(self))
        return real_read(self)

    monkeypatch.setattr(Path, "read_bytes", denied)
    with pytest.raises(SettingsError, match=r"config\.env can't be read \(Permission denied\); "
                                            "make it readable"):
        _local_settings(monkeypatch, data)


def test_a_local_client_without_a_home_needs_only_its_store_named(tmp_path, monkeypatch):
    from pathlib import Path

    from mayinsa.config import SettingsError

    def no_home():
        raise RuntimeError("Could not determine home directory.")

    _local_settings(monkeypatch, tmp_path)
    monkeypatch.setenv(names.DATA_DIR_ENV, "relative-only")
    monkeypatch.setattr(Path, "home", staticmethod(no_home))
    with pytest.raises(SettingsError, match="no data folder for the local store .*Could not "
                                            "determine home directory.*set "
                                            f"{names.DATA_DIR_ENV} to an absolute path, or "
                                            "DATABASE_URL"):
        load_settings()
    named_url = "sqlite:///" + (tmp_path / "named" / "m.db").as_posix()
    monkeypatch.setenv("DATABASE_URL", named_url)
    s = load_settings()
    assert (s.database_url, s.data_dir, s.own_env_path, s.local) == (
        named_url, None, None, True)


def test_settings_redacted_hides_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("ENV_FILE", str(tmp_path / "missing.env"))
    monkeypatch.setenv("DATABASE_URL", "postgresql://secret:pw@host/db")
    s = load_settings()
    red = s.redacted()
    assert red["database_url"] == "<set>"
    assert red["jwt_secret"] == "<set>"
    # the secret VALUE (creds) must never appear, only the <set> marker
    assert "postgresql://secret:pw@host/db" not in str(red)
    assert "pw@host" not in str(red)
