"""Where a local install keeps its files, and whether a place is safe for a SQLite file.

The data directory follows each platform's convention (no dependency for it):
``%LOCALAPPDATA%`` on Windows (machine-local, never roamed: a database must not be
copied between machines under a running writer), ``~/Library/Application Support`` on
macOS, ``$XDG_DATA_HOME`` (default ``~/.local/share``) elsewhere. ``names.DATA_DIR_ENV``
overrides it, from the process environment only: the settings file lives inside it.

SQLite's locking relies on the filesystem. sqlite.org: "All processes using a database
must be on the same host computer; WAL does not work over a network filesystem" (wal.html)
and "file locking of network files is very buggy and is not dependable" (faq.html). Sync
clients (OneDrive, Dropbox, ...) copy the file and its -wal/-shm companions apart; WSL
reaches a Windows drive (/mnt/c) through a translation layer, and Microsoft recommends
"against working across operating systems with your files". ``warnings`` names each of
these so ``doctor`` can say it. None of the local memory servers compared (Basic Memory,
Beads, LongMemory, the MCP reference server) checks for them.

Some clients start a server with a reduced environment (Codex and the MCP SDK pass a
fixed list of variables), so a setting only the user's shell has, like
``XDG_DATA_HOME``, can put the CLI and an agent's server in different directories;
``doctor`` says so, and ``install`` pins the data folder in the client's configuration.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from urllib.parse import urlsplit

from .. import names


@dataclass(frozen=True)
class DataDir:
    path: Path
    source: str  # what chose it, for doctor: names.DATA_DIR_ENV, "LOCALAPPDATA", ...


def data_dir(env: Mapping[str, str] | None = None, platform: str | None = None,
             home: Path | None = None) -> DataDir:
    env = os.environ if env is None else env
    platform = sys.platform if platform is None else platform

    def home_dir() -> Path:  # only when needed: a process may have no home (an image's uid)
        return Path.home() if home is None else home

    override = env.get(names.DATA_DIR_ENV)
    if override:
        chosen = Path(override).expanduser()
        rooted = (bool(PureWindowsPath(str(chosen)).root) if platform == "win32"
                  else PurePosixPath(chosen.as_posix()).is_absolute())
        if rooted:  # the same folder whichever folder a client starts in
            return DataDir(chosen, names.DATA_DIR_ENV)
        # each client resolves a relative path against its own folder: one per session
        return DataDir(home_dir() / chosen, f"{names.DATA_DIR_ENV} (relative: under home)")
    if platform == "win32":
        base = env.get("LOCALAPPDATA")
        if base:
            return DataDir(Path(base) / names.APP, "LOCALAPPDATA")
        return DataDir(home_dir() / "AppData" / "Local" / names.APP,
                       "home (LOCALAPPDATA unset)")
    if platform == "darwin":
        return DataDir(home_dir() / "Library" / "Application Support" / names.APP,
                       "macOS default")
    base = env.get("XDG_DATA_HOME")
    if base and PurePosixPath(base).is_absolute():  # the spec: a relative value is ignored
        return DataDir(Path(base) / names.APP, "XDG_DATA_HOME")
    return DataDir(home_dir() / ".local" / "share" / names.APP, "XDG default (~/.local/share)")


def database_url(directory: Path) -> str:
    return "sqlite:///" + (directory / names.DATABASE_FILE).as_posix()


# libpq's keyword form (`host=db user=app password='x y' dbname=app`), which psycopg
# accepts as DATABASE_URL as readily as a URL.
_DSN_PAIR = re.compile(r"(\w+)\s*=\s*('(?:[^'\\]|\\.)*'|\S+)")


def _server_parts(url: str) -> dict[str, str]:
    """host, port, dbname and password of a Postgres URL or keyword DSN."""
    if "://" in url:
        parts = urlsplit(url)
        try:
            port = parts.port
        except ValueError:
            port = None
        return {"host": parts.hostname or "", "port": str(port or ""),
                "dbname": parts.path.lstrip("/"), "password": parts.password or ""}
    found: dict[str, str] = {}
    for key, value in _DSN_PAIR.findall(url):
        if value.startswith("'") and value.endswith("'") and len(value) >= 2:
            value = re.sub(r"\\(.)", r"\1", value[1:-1])
        found[key.lower()] = value
    return {"host": found.get("host", found.get("hostaddr", "")), "port": found.get("port", ""),
            "dbname": found.get("dbname", ""), "password": found.get("password", "")}


def server_label(url: str) -> str:
    """A Postgres store by host, port and database, never its credentials (a URL or a
    keyword DSN alike)."""
    parts = _server_parts(url)
    port = f":{parts['port']}" if parts["port"] else ""
    return f"postgres at {parts['host'] or '?'}{port}/{parts['dbname']}"


def masked(url: str, text: str) -> str:
    """``text`` (a driver's error, say) with the store's password replaced: a store's
    label and its errors reach logs, stderr and an agent's tool result."""
    password = _server_parts(url)["password"]
    return text.replace(password, "***") if password else text


def ignored_folder_database(settings) -> Path | None:
    """The working folder's ``.env`` when it names a database a local client ignores
    (a local client never reads the folder it works in: that file is the folder's
    project's, and its DATABASE_URL is usually that application's)."""
    if not settings.local:
        return None
    from ..config import SettingsError, parse_env_file

    folder_env = Path(".env")
    try:
        if not folder_env.is_file():
            return None
        if settings.own_env_path and Path(settings.own_env_path).resolve() == folder_env.resolve():
            return None  # the data folder is this folder: then it is this client's own file
        values = parse_env_file(folder_env)
    except (OSError, SettingsError):
        return None
    if values.get("DATABASE_URL"):  # an empty one names none
        return folder_env.resolve()
    return None


def store_label(settings) -> str:
    """Which store a process uses and what named it, never a password: for a start's
    log, the CLI's note and doctor."""
    from ..store import sqlite_path

    path = sqlite_path(settings.database_url)
    where = path if path is not None else server_label(settings.database_url)
    return f"{where} ({settings.database_source})"


# --------------------------------------------------------------------------- risks

# Folders sync clients own (a path segment, compared without case). A database inside
# one is uploaded, and its companion files can arrive out of order on another machine.
_SYNCED_SEGMENTS = {"dropbox", "google drive", "googledrive", "my drive", "icloud drive",
                    "mobile documents", "com~apple~clouddocs", "box sync", "pcloud drive",
                    "nextcloud", "owncloud"}
_SYNC_ENV = ("OneDrive", "OneDriveConsumer", "OneDriveCommercial")

# Filesystems reached over a network, where SQLite's locks don't hold.
_NETWORK_FS = {"nfs", "nfs4", "cifs", "smb", "smb3", "smbfs", "afs", "ceph", "glusterfs",
               "fuse.sshfs", "sshfs", "fuse.rclone", "davfs", "fuse.davfs2", "fuse.s3fs",
               "fuse.gcsfuse", "lustre", "beegfs", "gpfs"}
# How WSL mounts Windows drives (and how VMs share host folders).
_HOST_SHARE_FS = {"9p", "drvfs", "virtiofs", "vboxsf", "vmhgfs", "fuse.vmhgfs-fuse"}

_DRIVE_REMOTE = 4  # GetDriveTypeW


_OCTAL = re.compile(r"\\([0-7]{3})")  # how the kernel writes a space, tab, newline, backslash


@dataclass(frozen=True)
class Mount:
    point: str
    fstype: str


def linux_mounts(text: str) -> list[Mount]:
    """``/proc/mounts`` lines: device, mount point (octal escapes), type, ..."""
    out = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 3:
            point = _OCTAL.sub(lambda m: chr(int(m.group(1), 8)), parts[1])
            out.append(Mount(point, parts[2]))
    return out


def _mount_of(path: PurePath, mounts: list[Mount]) -> Mount | None:
    best = None
    text = path.as_posix()
    for m in mounts:
        point = m.point.rstrip("/") or "/"
        if text == point or text.startswith(point + "/") or point == "/":
            if best is None or len(point) > len(best.point.rstrip("/") or "/"):
                best = m
    return best


def warnings(path: PurePath, *, env: Mapping[str, str], mounts: list[Mount] | None,
             wsl: bool, drive_type: Callable[[str], int] | None = None) -> list[str]:
    """Why ``path`` (the database file, resolved) is a risky home for it; [] if none
    is known. ``mounts`` is the mount table where the OS has one; ``drive_type`` is
    Windows' GetDriveTypeW for a drive root."""
    found: list[str] = []
    text = str(path)
    for var in _SYNC_ENV:
        root = env.get(var)
        if root and _under(path, root):
            found.append(f"it is inside a folder OneDrive syncs ({root}): sync clients copy "
                         "the database and its -wal/-shm files separately, which can corrupt "
                         "it; keep it in a folder no sync client watches")
            break
    else:
        synced = next((p for p in path.parts if p.lower() in _SYNCED_SEGMENTS
                       or p.lower().startswith("onedrive")), None)
        if synced:
            found.append(f"it is inside a synced folder ({synced!r}): sync clients copy the "
                         "database and its -wal/-shm files separately, which can corrupt it; "
                         "keep it in a folder no sync client watches")
    if text.startswith("\\\\") or text.startswith("//"):
        found.append("it is on a network share: SQLite's locking doesn't hold over a "
                     "network filesystem (sqlite.org: \"WAL does not work over a network "
                     "filesystem\"); keep it on a local disk")
    elif drive_type is not None and path.drive:
        if drive_type(path.drive + "\\") == _DRIVE_REMOTE:
            found.append(f"drive {path.drive} is a network drive: SQLite's locking doesn't "
                         "hold over a network filesystem; keep the database on a local disk")
    if mounts:
        mount = _mount_of(path, mounts)
        if mount and mount.fstype in _NETWORK_FS:
            found.append(f"it is on a network filesystem ({mount.fstype} at {mount.point}): "
                         "SQLite's locking doesn't hold there; keep it on a local disk")
        elif mount and mount.fstype in _HOST_SHARE_FS:
            if wsl:
                found.append(f"it is on a Windows drive mounted into WSL ({mount.point}, "
                             f"{mount.fstype}): locks taken in WSL don't reach Windows "
                             "processes; keep the database inside the WSL filesystem (e.g. "
                             "~/.local/share), and never share one file between Windows "
                             "and WSL clients")
            else:
                found.append(f"it is on a folder shared from another system ({mount.fstype} "
                             f"at {mount.point}): SQLite's locking may not hold there; keep "
                             "it on a local disk")
    return found


def _under(path: PurePath, root: str) -> bool:
    """``path`` is ``root`` or inside it, compared in ``path``'s own flavour (Windows
    paths without case), whatever system runs the check."""
    base = type(path)(root)
    if isinstance(path, PureWindowsPath):
        a, b = [p.lower() for p in path.parts], [p.lower() for p in base.parts]
    else:
        a, b = list(path.parts), list(base.parts)
    return len(a) >= len(b) and a[:len(b)] == b


def local_warnings(path: Path) -> list[str]:
    """``warnings`` for this machine: its mount table, WSL, Windows drive types."""
    mounts = None
    wsl = False
    drive_type = None
    if sys.platform.startswith("linux"):
        try:
            mounts = linux_mounts(Path("/proc/mounts").read_text(encoding="utf-8"))
        except OSError:
            mounts = None
        try:
            wsl = "microsoft" in Path("/proc/sys/kernel/osrelease").read_text().lower()
        except OSError:
            wsl = False
    elif sys.platform == "win32":
        import ctypes

        def drive_type(root: str) -> int:
            return int(ctypes.windll.kernel32.GetDriveTypeW(root))
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    return warnings(resolved, env=os.environ, mounts=mounts, wsl=wsl, drive_type=drive_type)
