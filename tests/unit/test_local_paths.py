"""Where a local install keeps its files, and the places doctor warns about."""

from __future__ import annotations

from pathlib import Path, PurePosixPath, PureWindowsPath

from mayinsa.local import paths
from mayinsa.names import APP, DATA_DIR_ENV

HOME = Path("/home/ana")


def test_the_data_dir_follows_each_platform_and_the_override_wins():
    def where(env: dict, platform: str) -> tuple[str, str]:
        d = paths.data_dir(env=env, platform=platform, home=HOME)
        return d.path.as_posix(), d.source

    assert where({DATA_DIR_ENV: "/srv/mem", "LOCALAPPDATA": "C:/L"}, "win32") == (
        "/srv/mem", DATA_DIR_ENV)
    assert where({"LOCALAPPDATA": "C:/Users/ana/AppData/Local"}, "win32") == (
        f"C:/Users/ana/AppData/Local/{APP}", "LOCALAPPDATA")
    # a client that strips the environment still lands in the same folder
    assert where({}, "win32") == (f"/home/ana/AppData/Local/{APP}",
                                  "home (LOCALAPPDATA unset)")
    assert where({}, "darwin")[0] == f"/home/ana/Library/Application Support/{APP}"
    assert where({"XDG_DATA_HOME": "/data/x"}, "linux") == (f"/data/x/{APP}",
                                                            "XDG_DATA_HOME")
    # the XDG spec: a relative value is ignored
    assert where({"XDG_DATA_HOME": "rel/x"}, "linux")[0] == f"/home/ana/.local/share/{APP}"
    assert where({}, "linux") == (f"/home/ana/.local/share/{APP}",
                                  "XDG default (~/.local/share)")


def test_a_data_dir_setting_needs_no_home_and_a_relative_one_is_under_home(monkeypatch):
    def no_home():
        raise RuntimeError("Could not determine home directory")

    monkeypatch.setattr(Path, "home", staticmethod(no_home))
    # an image's uid with no home still starts, when the data dir is named
    assert paths.data_dir(env={DATA_DIR_ENV: "/srv/mem"}, platform="linux").source == (
        DATA_DIR_ENV)
    assert paths.data_dir(env={DATA_DIR_ENV: r"D:\mem"}, platform="win32").source == (
        DATA_DIR_ENV)
    # each client would resolve a relative path against its own folder: all take home's
    rel = paths.data_dir(env={DATA_DIR_ENV: "mem-data"}, platform="linux", home=HOME)
    assert (rel.path.as_posix(), rel.source) == ("/home/ana/mem-data",
                                                 f"{DATA_DIR_ENV} (relative: under home)")


def test_a_server_store_is_named_without_its_password_in_either_dsn_form():
    url = "postgresql://app:s3cret@db.internal:5433/memory"
    keywords = "host=db.internal port=5433 user=app password='s3 cr\\'et' dbname=memory"
    assert paths.server_label(url) == "postgres at db.internal:5433/memory"
    assert paths.server_label(keywords) == "postgres at db.internal:5433/memory"
    assert paths.masked(url, "auth failed for s3cret") == "auth failed for ***"
    assert paths.masked(keywords, "auth failed for s3 cr'et") == "auth failed for ***"
    assert paths.server_label("dbname=x") == "postgres at ?/x"


def test_the_store_url_names_the_file_in_the_data_dir():
    assert paths.database_url(Path(f"/home/ana/.local/share/{APP}")) == (
        f"sqlite:////home/ana/.local/share/{APP}/memory.db")


def _warn(path, env=None, mounts=None, wsl=False, drive_type=None) -> list[str]:
    return paths.warnings(path, env=env or {}, mounts=mounts, wsl=wsl, drive_type=drive_type)


def test_synced_folders_are_named():
    one = PureWindowsPath(r"C:\Users\ana\OneDrive\data\memory.db")
    got = _warn(one, env={"OneDrive": r"C:\Users\ana\OneDrive"})
    assert len(got) == 1 and "folder OneDrive syncs (C:\\Users\\ana\\OneDrive)" in got[0]
    # the folder OneDrive names, compared in the path's own flavour on any host: a
    # Windows path without case, a macOS one exactly
    lower = PureWindowsPath(r"c:\users\ana\onedrive\data\memory.db")
    assert "folder OneDrive syncs" in _warn(lower, env={"OneDrive": r"C:\Users\ana\OneDrive"})[0]
    mac = PurePosixPath("/Users/ana/Library/CloudStorage/OneDrive-Personal/m.db")
    assert "folder OneDrive syncs" in _warn(mac, env={
        "OneDrive": "/Users/ana/Library/CloudStorage/OneDrive-Personal"})[0]
    assert "folder OneDrive syncs" not in " ".join(_warn(
        PurePosixPath("/Users/ana/OneDrive-old/m.db"), env={"OneDrive": "/Users/ana/OneDrive"}))
    business = PureWindowsPath(r"C:\Users\ana\OneDrive - Contoso\memory.db")
    assert "synced folder ('OneDrive - Contoso')" in _warn(business)[0]
    assert "synced folder ('Dropbox')" in _warn(PurePosixPath("/home/ana/Dropbox/m.db"))[0]
    icloud = PurePosixPath("/Users/ana/Library/Mobile Documents/com~apple~CloudDocs/m.db")
    assert "synced folder" in _warn(icloud)[0]
    # a folder that merely contains a sync client's name elsewhere is not one
    assert _warn(PurePosixPath("/home/ana/dropbox-notes-export/m.db")) == []
    assert _warn(PureWindowsPath(r"C:\Users\ana\AppData\Local\memory-app\memory.db")) == []


def test_network_locations_are_named():
    unc = PureWindowsPath(r"\\nas\share\memory-app\memory.db")
    assert "network share" in _warn(unc)[0]
    mapped = PureWindowsPath(r"Z:\memory-app\memory.db")
    assert "drive Z: is a network drive" in _warn(mapped, drive_type=lambda root: 4)[0]
    assert _warn(mapped, drive_type=lambda root: 3) == []  # a fixed disk
    mounts = [paths.Mount("/", "ext4"), paths.Mount("/mnt/team", "nfs4")]
    assert "network filesystem (nfs4 at /mnt/team)" in _warn(
        PurePosixPath("/mnt/team/fg/memory.db"), mounts=mounts)[0]
    assert _warn(PurePosixPath("/home/ana/m.db"), mounts=mounts) == []


def test_a_windows_drive_inside_wsl_is_named_with_what_to_do():
    # the table's order is the kernel's, not by length: "/" last is the hard case
    mounts = [paths.Mount("/mnt/c", "9p"), paths.Mount("/mnt/cache", "ext4"),
              paths.Mount("/", "ext4")]
    got = _warn(PurePosixPath("/mnt/c/Users/ana/memory.db"), mounts=mounts, wsl=True)
    assert len(got) == 1 and "Windows drive mounted into WSL (/mnt/c, 9p)" in got[0]
    assert "never share one file between Windows and WSL clients" in got[0]
    # the longest mount point decides: /mnt/cache is not /mnt/c
    assert _warn(PurePosixPath("/mnt/cache/m.db"), mounts=mounts, wsl=True) == []
    # the same kind of mount outside WSL: a folder shared into a VM
    assert "shared from another system (9p at /mnt/c)" in _warn(
        PurePosixPath("/mnt/c/m.db"), mounts=mounts, wsl=False)[0]


def test_the_mount_table_is_read_as_the_kernel_writes_it():
    text = ("/dev/sda1 / ext4 rw,relatime 0 0\n"
            "server:/export /mnt/my\\040share nfs4 rw 0 0\n"
            "C:\\134 /mnt/c 9p rw,dirsync 0 0\n")
    assert paths.linux_mounts(text) == [paths.Mount("/", "ext4"),
                                        paths.Mount("/mnt/my share", "nfs4"),
                                        paths.Mount("/mnt/c", "9p")]
