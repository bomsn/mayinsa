"""Configuration loader with the standalone-relocatability contract.

Settings carry no product prefix (DATABASE_URL, DOMAIN, API_TOKEN, ...; see
.env.example). Where each key is read from:

- a server process (``serve``, ``migrate``, ``user``): the process environment, then a
  non-empty value in its own .env (the working folder's, or the file ENV_FILE names).
  It owns its environment (a container's), so the environment wins.
- a local client (``enter_local_mode``): a non-empty value in its data folder's
  config.env, then the process environment. It runs in a user's shell, where these
  names often belong to other programs (a dev shell's DATABASE_URL is an application's),
  so the file written for this product wins; the environment fills what it leaves out
  (the operator's CLI in the server's container, which has no config.env).

An empty value in a file counts as missing. Nothing here mutates os.environ; the
resolver merges into an in-memory view so precedence is explicit and testable.
"""

from __future__ import annotations

import logging
import re
import secrets
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any

from . import names
from .env_file import SettingsError
from .setting_sources import PROCESS_ENV, Resolver

# DATABASE_URL naming a local SQLite file instead of a Postgres server.
SQLITE_URL_PREFIX = "sqlite:///"
_SCHEME = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*)://")


def _absolute(path: str) -> bool:
    """A path that names the same file from any folder (on Windows a rooted one, such as
    C:/x or /x, as the data folder's own rule reads it)."""
    if sys.platform == "win32":
        return bool(PureWindowsPath(path).root)
    return PurePosixPath(path).is_absolute()


# Environment settings that can choose a local process's store: a process started with
# --data-dir drops them so that folder alone decides (cli._pinned), and install compares
# what a terminal with one resolves (local/install.py).
STORE_SETTINGS_ENV = ("DATABASE_URL",)


# A local client (the stdio MCP server, the everyday CLI) runs in whatever folder the
# user works in, so it must not read that folder's .env: it belongs to the user's own
# project, whose DATABASE_URL names their application's database. Its settings live
# in the data directory instead, its default store is a SQLite file there, and there
# is no parent fallback unless one is named. Set once by those entry points, before
# anything reads the settings; a server process never sets it.
_local_mode = False


def enter_local_mode() -> None:
    global _local_mode
    _local_mode = True
    get_settings.cache_clear()


def number(key: str, default: int) -> int:
    """A whole number this package has no setting for: an extension's own."""
    resolver = Resolver(_local_mode)
    value = resolver.get_int(key, default)
    for problem in resolver.problems:
        logging.getLogger(names.APP).warning("setting: %s", problem)
    return value


def words(key: str) -> str | None:
    """Text this package has no setting for: an extension's own."""
    return Resolver(_local_mode).get(key)


@dataclass(frozen=True)
class Settings:
    database_url: str
    host: str
    port: int
    domain: str
    # The website above this address, when there is one: it may be told that somebody is signed in.
    static_site_domain: str
    api_token: str | None
    redis_url: str | None
    rate_limit_per_min: int
    ip_rate_limit_per_min: int
    person_rate_limit_per_min: int
    relevance_backend: str
    embeddings_enabled: bool
    embed_model: str
    embed_min_similarity: float
    context_token_budget: int
    pinned_max_rules: int
    pinned_max_chars: int
    pinned_global_max_rules: int
    pinned_global_max_chars: int
    pinned_titles_max_chars: int
    time_zone: str | None  # the clock a day is meant on, where nobody chose one
    onquery_topk: int
    digest_default_n: int
    content_max_chars: int
    metadata_max_bytes: int
    neardup_threshold: float
    similar_threshold: float
    body_max_chars: int
    statement_timeout_ms: int
    idle_tx_timeout_ms: int
    lock_timeout_ms: int
    max_workers: int
    allow_insecure: bool
    allow_hard_delete: bool
    oauth_enabled: bool
    jwt_secret: str
    oauth_access_ttl: int
    open_signup: bool
    session_ttl: int
    log_level: str
    own_env_path: str | None  # None: a local client with no data folder
    # Where DATABASE_URL was found (None: nowhere, the default store).
    database_origin: str | None
    # A local client (enter_local_mode), and the data directory it resolved (else None).
    local: bool
    data_dir: str | None
    # A local MCP server logs each tool call's counts (never memory text) in the data
    # directory (local/calls.py); CALL_LOG=off stops it.
    call_log: bool = True
    # Explicit owner user UUID assigned to the static API_TOKEN operator when no admin user
    # lookup should be needed.
    operator_user_id: str | None = None
    # Transactional email (AWS SES or standard SMTP) & public account lifecycle security.
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_user: str | None = None
    smtp_password: str | None = None
    smtp_from: str = ""
    require_email_verification: bool = False
    login_max_attempts: int = 5
    login_lockout_seconds: int = 900
    # What one account may hold (0 = unlimited), unless an extension says it for each.
    quota_max_projects: int = 25
    quota_max_memories: int = 10000
    quota_max_agent_keys: int = 25
    log_format: str = "text"
    # The hosted product's own server: it stops when its extension is missing (extensions.py).
    hosted: bool = False
    # Settings that were given but couldn't be used (a number that isn't one, a key a
    # local client never reads from its file): their defaults apply, never silently. A
    # server logs them at startup; a local client says them (CLI notes, doctor).
    problems: tuple[str, ...] = ()
    # keys whose values must never be printed
    _secret_keys: tuple[str, ...] = field(
        default=("database_url", "api_token", "redis_url", "jwt_secret", "smtp_password"),
        repr=False,
    )

    @property
    def uses_sqlite(self) -> bool:
        """The store is a local SQLite file. The memory service runs the same on it; the
        server features (accounts, OAuth, pgvector) need Postgres."""
        return self.database_url.startswith(SQLITE_URL_PREFIX)

    @property
    def database_source(self) -> str:
        """``DATABASE_URL from the process environment``, or ``the data folder's own``
        (no setting named one): for a person."""
        if self.database_origin is None:
            return "the data folder's own"
        return f"DATABASE_URL from {self.database_origin}"

    @property
    def store_from_environment(self) -> bool:
        """The store came from DATABASE_URL in the environment, which in a shell is
        often some application's: a local client says which store it uses."""
        return self.database_origin == PROCESS_ENV

    @property
    def oauth_active(self) -> bool:
        """OAuth is served: enabled, and on a store that keeps its state (Postgres)."""
        return self.oauth_enabled and not self.uses_sqlite

    def redacted(self) -> dict[str, str]:
        """A log-safe view: secrets shown only as set/unset, never their values."""
        out: dict[str, str] = {}
        for k, v in self.__dict__.items():
            if k.startswith("_"):
                continue
            if k in self._secret_keys:
                out[k] = "<set>" if v else "<unset>"
            else:
                out[k] = str(v)
        return out


def local_store(env: Mapping[str, str]) -> tuple[str, str | None]:
    """The store a local process with environment ``env`` would use, and where the
    setting that named it came from (None: the data folder's own), decided exactly as
    such a process decides it. Raises SettingsError as that process would."""
    r = Resolver(local=True, env=env)
    origin, database = _store(r)
    return database, origin


# The store a server uses when nothing names one: the compose file's development database.
SERVER_DEFAULT_DATABASE = (f"postgresql://{names.APP}:{names.APP}@localhost:5432/"
                           f"{names.APP}")


def _store(r: Resolver) -> tuple[str | None, str]:
    """(where DATABASE_URL came from or None, the store's URL)."""
    database_key = "DATABASE_URL"
    default_database: str | None
    if r.local:
        from .local.paths import database_url

        default_database = database_url(r.data_dir.path) if r.data_dir else None
    else:
        default_database = SERVER_DEFAULT_DATABASE
    database_origin = r.source(database_key)
    database = r.get(database_key, default_database)
    if not database:
        raise SettingsError(f"no data folder for the local store ({r.data_dir_error}): set "
                            f"{names.DATA_DIR_ENV} to an absolute path, or DATABASE_URL to "
                            "the store to use")
    # a scheme is RFC 3986's (letters first, then letters, digits, + - .), so a libpq
    # keyword string with :// inside a value (a password) is never read as one, and only
    # the scheme itself is ever repeated back
    found = _SCHEME.match(database)
    scheme = found.group(1).lower() if found else None
    # DATABASE_URL in a shell is often some application's: the way out first
    generic = ("; DATABASE_URL comes from the environment, where it often names an "
               f"application's database: name the memory store in {r.own_path} (that "
               "file wins over the environment), or unset DATABASE_URL"
               if r.local and r.own_path and database_origin == PROCESS_ENV else "")
    if scheme is not None and scheme not in ("postgresql", "postgres", "sqlite"):
        # never "postgres at ..." for a store this service can't use (a libpq keyword
        # string, "host=... dbname=...", has no scheme and is Postgres's own)
        raise SettingsError(f"{database_key} names a {scheme} database; the store is a "
                            "SQLite file (sqlite:///<path>) or a Postgres server "
                            f"(postgresql://...){generic}")
    if scheme == "sqlite" and not database.startswith(SQLITE_URL_PREFIX):
        raise SettingsError(f"{database_key} names a SQLite file as sqlite://...; it is "
                            "sqlite:/// and then the path (three slashes: sqlite:///memory.db, "
                            f"sqlite:///C:/data/memory.db){generic}")
    if database.startswith(SQLITE_URL_PREFIX):
        named = database[len(SQLITE_URL_PREFIX):]
        if not named or named == ":memory:" or named.startswith("file:"):
            # every thread and process must open the same file (store.sqlite.path_of)
            raise SettingsError(f"{database_key}={database} names no database file (an "
                                "in-memory or URI database is private to one connection): "
                                "give the file's path, sqlite:///<path>")
    if r.local and database.startswith(SQLITE_URL_PREFIX):
        # A local client starts in whatever folder the agent works in (the user's own
        # project): a relative file there would be a different, empty store per folder.
        # A relative path is the data folder's.
        relative = database[len(SQLITE_URL_PREFIX):]
        if not _absolute(relative):
            if not r.data_dir:
                raise SettingsError(f"{database_key}={database} is a relative path, which a "
                                    "local client reads in its data folder, and there is "
                                    f"none ({r.data_dir_error}): give an absolute path")
            database = SQLITE_URL_PREFIX + (r.data_dir.path / relative).as_posix()
    return database_origin, database


def _domain(r: Resolver) -> str:
    return r.get("DOMAIN", "localhost") or "localhost"


def _mail(r: Resolver) -> dict[str, Any]:
    host = (r.get("SMTP_HOST") or "").strip() or None
    return {
        "smtp_host": host,
        "smtp_port": r.get_int("SMTP_PORT", 587),
        "smtp_user": (r.get("SMTP_USER") or "").strip() or None,
        "smtp_password": r.get("SMTP_PASSWORD") or None,
        "smtp_from": (r.get("SMTP_FROM") or f"{names.DISPLAY_NAME} <no-reply@{_domain(r)}>").strip(),
        "require_email_verification": r.get_bool("REQUIRE_EMAIL_VERIFICATION", bool(host)),
    }


def _pack(r: Resolver) -> dict[str, int]:
    """What a context pack has room for: the rules in force have caps of their own, and the
    token budget is for records, references and matches."""
    return {
        "context_token_budget": r.get_int("CONTEXT_TOKEN_BUDGET", 1500),
        "pinned_max_rules": r.get_int("PINNED_MAX_RULES", 30),
        "pinned_max_chars": r.get_int("PINNED_MAX_CHARS", 6000),
        "pinned_global_max_rules": r.get_int("PINNED_GLOBAL_MAX_RULES", 15),
        "pinned_global_max_chars": r.get_int("PINNED_GLOBAL_MAX_CHARS", 4000),
        "pinned_titles_max_chars": r.get_int("PINNED_TITLES_MAX_CHARS", 15000),
        "time_zone": r.get("TIME_ZONE") or None,
        "onquery_topk": r.get_int("ONQUERY_TOPK", 5),
        "digest_default_n": r.get_int("DIGEST_DEFAULT_N", 5),
    }


def _addresses(r: Resolver) -> dict:
    """Where the server listens, and the names it is reached by."""
    return {
        "host": r.get("HOST", "0.0.0.0") or "0.0.0.0",
        "port": r.get_int("PORT", 8080),
        "domain": _domain(r),
        "static_site_domain": r.get("STATIC_SITE_DOMAIN", "") or "",
    }


def load_settings() -> Settings:
    r = Resolver(local=_local_mode)
    database_origin, database = _store(r)
    # JWT signing key: prefer a dedicated secret (deploy.sh generates one), fall back to
    # the shared API token, else a random per-process key for local
    # dev. Never a hardcoded literal — a fixed default in a public repo would let anyone
    # forge session cookies and access tokens. An empty api_token on a public domain is
    # already blocked by the boot guard in http_api.create_app().
    jwt_secret = r.get("JWT_SECRET") or r.get("API_TOKEN") or secrets.token_urlsafe(32)
    settings = Settings(
        database_url=database,
        **_addresses(r),
        api_token=r.get("API_TOKEN") or None,
        redis_url=r.get("REDIS_URL") or None,
        rate_limit_per_min=r.get_int("RATE_LIMIT_PER_MIN", 0),
        ip_rate_limit_per_min=r.get_int("IP_RATE_LIMIT_PER_MIN", 0),
        person_rate_limit_per_min=r.get_int("PERSON_RATE_LIMIT_PER_MIN", 0),
        relevance_backend=(r.get("RELEVANCE_BACKEND", "pg_text") or "pg_text").lower(),
        embeddings_enabled=r.get_bool("EMBEDDINGS", False),
        embed_model=r.get("EMBED_MODEL", "BAAI/bge-small-en-v1.5") or "",
        embed_min_similarity=r.get_float("EMBED_MIN_SIMILARITY", 0.6),
        **_pack(r),
        content_max_chars=r.get_int("CONTENT_MAX_CHARS", 2000),
        metadata_max_bytes=r.get_int("METADATA_MAX_BYTES", 8192),
        neardup_threshold=r.get_float("NEARDUP_THRESHOLD", 0.82),
        # Floor of the "similar" band returned on writes (below the auto-dedup threshold).
        # Calibrated: distinct ideas score <= 0.59, rewordings 0.61-0.74.
        similar_threshold=r.get_float("SIMILAR_THRESHOLD", 0.60),
        body_max_chars=r.get_int("BODY_MAX_CHARS", 16000),
        statement_timeout_ms=r.get_int("STATEMENT_TIMEOUT_MS", 15000),
        idle_tx_timeout_ms=r.get_int("IDLE_TX_TIMEOUT_MS", 30000),
        lock_timeout_ms=r.get_int("LOCK_TIMEOUT_MS", 10000),
        max_workers=r.get_int("MAX_WORKERS", 10),
        allow_insecure=r.get_bool("ALLOW_INSECURE", False),
        allow_hard_delete=r.get_bool("ALLOW_HARD_DELETE", True),
        oauth_enabled=r.get_bool("OAUTH_ENABLED", True),
        jwt_secret=jwt_secret,
        oauth_access_ttl=r.get_int("OAUTH_ACCESS_TTL", 28800),
        open_signup=r.get_bool("OPEN_SIGNUP", True),
        session_ttl=r.get_int("SESSION_TTL", 2592000),
        log_level=(r.get("LOG_LEVEL", "INFO") or "INFO").upper(),
        own_env_path=r.own_path,
        database_origin=database_origin,
        local=r.local,
        data_dir=str(r.data_dir.path) if r.data_dir is not None else None,
        call_log=r.get_bool("CALL_LOG", True),
        operator_user_id=(r.get("OPERATOR_USER_ID") or "").strip() or None,
        **_mail(r),
        login_max_attempts=max(0, r.get_int("LOGIN_MAX_ATTEMPTS", 5)),
        login_lockout_seconds=max(0, r.get_int("LOGIN_LOCKOUT_SECONDS", 900)),
        quota_max_projects=max(0, r.get_int("QUOTA_MAX_PROJECTS", 25)),
        quota_max_memories=max(0, r.get_int("QUOTA_MAX_MEMORIES", 10000)),
        quota_max_agent_keys=max(0, r.get_int("QUOTA_MAX_AGENT_KEYS", 25)),
        log_format="json" if (r.get("LOG_FORMAT", "text") or "text").strip().lower() == "json" else "text",
        hosted=r.get_bool("HOSTED", False),
    )
    problems = list(r.problems)
    if r.local:  # a server's own .env also holds deploy.sh's keys, which the app never reads
        for key in r.unread_own_keys():
            problems.append(
                f"{key} in {r.own_path} is read only from the environment (the client's MCP "
                "config)" if key in (names.DATA_DIR_ENV, names.PROJECT_ENV) else
                f"{key} in {r.own_path} is not a setting (a misspelling?); it is ignored")
    return replace(settings, problems=tuple(problems)) if problems else settings


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide singleton. Call load_settings() directly in tests for isolation."""
    return load_settings()
