"""``doctor``: what a local install would do, and what is wrong with it. It never writes
to the database and never creates one: an existing file is opened read-only (reading a
WAL database may create its -wal/-shm companions, as any reader does). To learn whether
clients can write in an existing data folder, it creates and removes one empty probe
file there (asking the OS doesn't tell on Windows).

Each check is a line: ``ok``, ``warn`` (works, but a risk worth fixing) or ``fail``
(the store can't be used as it is). The exit status is 1 when any check failed.
"""

from __future__ import annotations

import os
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path

from .. import migrate, migrate_sqlite, names, oslock
from ..config import Settings, SettingsError, get_settings
from ..store import sqlite_path
from ..store.sqlite import read_only_uri
from . import binding as _binding
from . import paths, startup

OK, WARN, FAIL = "ok", "warn", "fail"


@dataclass(frozen=True)
class Check:
    status: str
    topic: str
    text: str


def run(settings: Settings | None = None) -> list[Check]:
    if settings is None:
        try:
            settings = get_settings()
        except SettingsError as e:  # nothing else can be checked without them
            return [Check(FAIL, "settings", str(e))]
    checks: list[Check] = []
    path = sqlite_path(settings.database_url)
    if settings.data_dir:
        checks.extend(_data_dir_checks(settings))
    if settings.own_env_path:
        config_file = Path(settings.own_env_path)
        checks.append(Check(OK, "settings", f"{config_file} "
                            f"({'read' if config_file.is_file() else 'none there'})"))
    checks.extend(Check(WARN, "settings", problem) for problem in settings.problems)
    checks.extend(_shell_only_checks(settings))
    checks.extend(_folder_env_checks(settings))

    if path is None:
        server = _server_checks(settings)
        checks.extend(server)
        usable = not any(c.status == FAIL for c in server)
    else:
        checks.extend(_sqlite_checks(path, settings))
        usable = True
    checks.extend(_binding_checks(path, settings, server_usable=usable))
    checks.extend(_client_checks())
    return checks


def _client_checks() -> list[Check]:
    """The agent clients `install` connected: whether each still starts the command and
    pins the data folder and project this terminal uses (a client pinned to another
    folder works on another store, and nothing else would say so)."""
    from . import install

    try:
        return install.installed_checks()
    except Exception as e:  # noqa: BLE001 - a client's file must never stop doctor
        return [Check(WARN, "clients", f"couldn't read the agent clients' settings: {e}")]


def _server_checks(settings: Settings) -> list[Check]:
    """A Postgres store is its server's to migrate; doctor checks what a local client
    will meet there: reachable, holding this service's tables, at a level it knows."""
    label = paths.store_label(settings)
    try:
        level, shipped = migrate.schema_levels()
    except Exception as e:  # noqa: BLE001 - reported, with the password masked
        detail = paths.masked(settings.database_url, f"{type(e).__name__}: {e}")
        return [Check(FAIL, "store", f"{label}: can't be reached ({detail})")]
    if level == 0:
        return [Check(FAIL, "store", (
            f"{label} holds no {names.APP} tables; a local client never migrates a server's "
            "database. If it isn't your memory store, name yours as DATABASE_URL in "
            f"{_settings_file(settings)}, or unset that setting"))]
    out = [Check(OK, "store", f"{label}; migrated by its server's deploy")]
    if level > shipped:
        out.append(Check(WARN, "schema", (
            f"level {level}, newer than this build ({names.release()}, level {shipped}): it "
            "keeps working (a server's schema changes are additive); upgrade this client")))
    elif level < shipped:
        out.append(Check(FAIL, "schema", (
            f"level {level}, older than this build ({names.release()}, level {shipped}): "
            f"run `{names.APP} migrate` on the server")))
    else:
        out.append(Check(OK, "schema", f"level {level} (this build: {shipped})"))
    return out


def _shell_only_checks(settings: Settings) -> list[Check]:
    """Settings this shell has that an agent's server may not: Codex and the MCP SDK
    start a server with a fixed list of variables plus what the client's config sets,
    so an exported data folder or project reaches this command but not that server. (A
    store named in this shell is the store check's: the data folder's config.env wins
    over it.)"""
    if not settings.local:
        return []
    exported = [key for key in (names.DATA_DIR_ENV, names.PROJECT_ENV)
                if os.environ.get(key, "").strip()]
    if not exported:
        return []
    return [Check(WARN, "settings", (
        f"{', '.join(exported)} {'is' if len(exported) == 1 else 'are'} set in this shell; an "
        "MCP client passes its processes only what its own config sets, or the agents use "
        f"another store or project (`{names.APP} install <client>` gives each client's "
        "processes this shell's data folder and project)"))]


def _settings_file(settings: Settings) -> str:
    return settings.own_env_path or f"{names.CONFIG_FILE} in the data folder"


def _cant_write(folder: Path) -> str | None:
    """Why a file can't be created in ``folder``, or None. Tried for real, with a probe
    file removed at once: on Windows ``os.access`` sees only the read-only flag (never an
    ACL denial, never on a folder), so it says "writable" where a write then fails."""
    probe = folder / f".{names.APP}-doctor-{os.getpid()}.probe"
    try:
        probe.write_bytes(b"")
    except OSError as e:
        return e.strerror or str(e)
    try:
        probe.unlink()
    except OSError:
        pass
    return None


def _data_dir_checks(settings: Settings) -> list[Check]:
    chosen = paths.data_dir()
    folder = Path(settings.data_dir)
    if folder.exists() and not folder.is_dir():
        return [Check(FAIL, "data dir", f"{folder} is a file; the data dir must be a folder "
                      f"(set {names.DATA_DIR_ENV} to another place)")]
    denied = _cant_write(folder) if folder.is_dir() else None
    if denied:
        return [Check(FAIL, "data dir", f"{folder} can't be written to ({denied}); every "
                      "client writes its store and locks there (fix its permissions, or set "
                      f"{names.DATA_DIR_ENV} to a folder you own)")]
    out = [Check(OK, "data dir", f"{settings.data_dir} (from {chosen.source})")]
    if os.environ.get(names.DATA_DIR_ENV):
        return out
    pin = (f"set {names.DATA_DIR_ENV}={settings.data_dir} in the client's MCP config so "
           "every client uses this folder")
    if sys.platform.startswith("linux") and os.environ.get("XDG_DATA_HOME"):
        out.append(Check(WARN, "data dir", (
            "XDG_DATA_HOME is set in this shell; an MCP client that starts its server with "
            "a reduced environment (Codex, the MCP SDK) won't pass it, and that server "
            f"would use ~/.local/share instead: {pin}")))
    elif sys.platform == "win32" and os.environ.get("LOCALAPPDATA"):
        fallback = paths.data_dir(env={}).path
        if os.path.normcase(str(fallback)) != os.path.normcase(str(chosen.path)):
            out.append(Check(WARN, "data dir", (
                f"LOCALAPPDATA is not under your profile; a client that doesn't pass it "
                f"would use {fallback} instead: {pin}")))
    return out


def _folder_env_checks(settings: Settings) -> list[Check]:
    """A local client never reads the working folder's .env; say so when it would have
    named a store, so nobody wonders why their DATABASE_URL isn't used."""
    if not settings.local:
        return []
    out: list[Check] = []
    ignored = paths.ignored_folder_database(settings)
    if ignored is not None:
        out.append(Check(WARN, "settings", (
            f"{ignored} names a database; local commands ignore this folder's .env (it "
            "belongs to the folder's project). To use that database for memory, set "
            f"DATABASE_URL in {_settings_file(settings)}")))
    if settings.store_from_environment:
        out.append(Check(WARN, "store", (
            "the store comes from DATABASE_URL in the environment, which often names an "
            f"application's database; DATABASE_URL in {_settings_file(settings)} picks the "
            "store for local clients (that file wins over the environment)")))
    return out


def _sqlite_checks(path: str, settings: Settings) -> list[Check]:
    out: list[Check] = []
    file = Path(path)
    shipped = migrate_sqlite.shipped_level()
    for warning in paths.local_warnings(file):
        out.append(Check(WARN, "location", f"{file}: {warning}"))
    if not file.exists():
        out.append(Check(OK, "store", f"{file} ({settings.database_source}; not created yet: "
                         f"the first client start creates it at schema level {shipped})"))
        return out
    size = file.stat().st_size
    out.append(Check(OK, "store", f"{file} ({settings.database_source}; {size:,} bytes; "
                     f"SQLite {sqlite3.sqlite_version})"))
    if not os.access(file, os.W_OK):
        out.append(Check(FAIL, "store", f"{file} is read-only; clients can read it but every "
                         "write fails (fix its permissions)"))
    backups = sorted(file.parent.glob(f"{file.name}.before-*.bak"))
    if backups:  # what a start copied before migrating: one way back after damage
        out.append(Check(OK, "backups", f"{len(backups)} beside it, the newest {backups[-1].name}"))
    damaged = (f"; to recover, move {file.name} aside (the next start creates an empty "
               f"store) and `{names.APP} import` your last export, or put back a backup "
               "listed here (copy it over the moved file's name)")

    def why(e: sqlite3.Error) -> str:
        """The way back for damage only: a store that is locked or that this user may
        not read is whole, and moving it aside would start an empty one."""
        said = str(e).lower()
        if any(word in said for word in ("malformed", "not a database", "corrupt")):
            return f"{e}{damaged}"
        return (f"{e}; the file looks whole: another program may be holding it, or this "
                "user may not read it (check its permissions)")

    try:
        conn = sqlite3.connect(read_only_uri(file), uri=True,
                               timeout=settings.lock_timeout_ms / 1000)
    except sqlite3.Error as e:
        out.append(Check(FAIL, "store", f"can't be opened: {why(e)}"))
        return out
    try:
        level = conn.execute("PRAGMA user_version").fetchone()[0]
        if level > shipped:
            out.append(Check(FAIL, "schema", (
                f"level {level}, but this build ({names.release()}) knows up to {shipped}: a "
                "newer release migrated it; upgrade this client")))
        elif level < shipped:
            out.append(Check(OK, "schema", f"level {level}; the next client start migrates "
                             f"it to {shipped} (backing it up first)"))
        else:
            out.append(Check(OK, "schema", f"level {level} (this build: {shipped})"))
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        out.append(Check(OK if mode == "wal" else WARN, "journal",
                         mode + ("" if mode == "wal" else ": expected wal (readers then run "
                                 "beside a writer); the next client start sets it")))
        integrity = conn.execute("PRAGMA quick_check").fetchone()[0]
        out.append(Check(OK, "integrity", integrity) if integrity == "ok"
                   else Check(FAIL, "integrity", f"{integrity}{damaged}"))
        out.extend(_ledger_checks(conn))
    except sqlite3.Error as e:
        out.append(Check(FAIL, "store", f"can't be read: {why(e)}"))
    finally:
        conn.close()
    lock = startup.lock_path(path)
    if Path(lock).exists():
        try:
            with oslock.exclusive(lock) as free:
                if not free:
                    out.append(Check(WARN, "startup", "another client is preparing the "
                                     "store right now (or is stuck holding its lock)"))
        except OSError as e:  # a client starting here would fail the same way
            out.append(Check(FAIL, "startup", f"the start lock {lock} can't be opened: {e}; "
                             "every client takes it before using the store"))
    return out


def _ledger_checks(conn: sqlite3.Connection) -> list[Check]:
    has = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                       "AND name = 'fg_deploy_migrations'").fetchone()
    if not has:
        return []
    rows = conn.execute("SELECT id, status, detail FROM fg_deploy_migrations "
                        "WHERE status <> 'applied' ORDER BY id").fetchall()
    if not rows:
        return [Check(OK, "data steps", "all applied")]
    return [Check(FAIL if status == "failed" else WARN, "data steps",
                  f"{mid} {status}: {detail or ''} (retried at the next client start)")
            for mid, status, detail in rows]


def _binding_checks(path: str | None, settings: Settings, server_usable: bool) -> list[Check]:
    b = _binding.find()
    if b.error:
        return [Check(FAIL, "binding", f"{b.error} (from {b.cwd})")]
    if not b.project:
        return [Check(OK, "binding", f"none for {b.cwd}: tools need project; "
                      f"`{names.APP} bind <project>` binds this folder")]
    if path is not None:
        exists = _project_exists(path, b.project)
    else:
        exists = _server_project_exists(b.project) if server_usable else None
    tail = ("" if exists is not False
            else f"; it doesn't exist yet: `{names.APP} bind {b.project}` creates it")
    return [Check(OK if exists is not False else WARN, "binding",
                  f'project "{b.project}" (from {b.source}){tail}')]


def _project_exists(path: str, slug: str) -> bool | None:
    if not Path(path).exists():
        return False
    try:
        conn = sqlite3.connect(read_only_uri(Path(path)), uri=True)
        try:
            return conn.execute("SELECT 1 FROM fg_projects WHERE slug = ?",
                                (slug,)).fetchone() is not None
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def _server_project_exists(slug: str) -> bool | None:
    from ..store import get_store

    try:
        with get_store().read() as tx:
            return tx.project(slug) is not None
    except Exception:  # noqa: BLE001 - the store check above already said what is wrong
        return None


def render(checks: list[Check]) -> str:
    lines = [f"{names.APP} doctor ({names.release()})"]
    width = max((len(c.topic) for c in checks), default=0)
    lines += [f"{c.status:<4}  {c.topic:<{width}}  {c.text}" for c in checks]
    return "\n".join(lines)


def failed(checks: list[Check]) -> bool:
    return any(c.status == FAIL for c in checks)
