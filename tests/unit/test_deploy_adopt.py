"""deploy.sh's adapter for a server deployed before the rename (scripts/deploy_adopt.sh),
run in bash as deploy.sh sources it: a server's .env loses the FG_ prefix without
losing a value, and its bundled database keeps its volume, role and database."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ADAPTER = Path(__file__).resolve().parents[2] / "scripts" / "deploy_adopt.sh"
BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(BASH is None, reason="needs bash, as deploy.sh does")

# deploy.sh's own helpers, as it defines them before sourcing the adapter.
HELPERS = r"""
set -euo pipefail
log()  { printf 'log: %s\n' "$*"; }
warn() { printf 'warn: %s\n' "$*" >&2; }
die()  { printf 'die: %s\n' "$*" >&2; exit 1; }
upsert_env_var() {
  local key="$1" value="$2" f=".env" tmp
  [ -f "$f" ] || touch "$f"
  if grep -qE "^${key}=" "$f"; then
    tmp=$(mktemp); awk -v k="$key" -v v="$value" 'BEGIN{FS=OFS="="} $1==k{$0=k"="v} {print}' "$f" > "$tmp"; mv "$tmp" "$f"
  else
    printf '%s=%s\n' "$key" "$value" >> "$f"
  fi
}
own_get() { grep -E "^$1=" .env 2>/dev/null | tail -1 | cut -d= -f2- ; }
"""


def _bash(folder: Path, script: str, path_first: Path | None = None) -> str:
    env = dict(os.environ)
    if path_first is not None:
        env["PATH"] = str(path_first) + os.pathsep + env["PATH"]
    adapter = ADAPTER.as_posix()
    r = subprocess.run([BASH, "-c", f"{HELPERS}\n. '{adapter}'\n{script}"], cwd=folder,
                       env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return r.stdout


def _env(folder: Path) -> str:
    return (folder / ".env").read_text(encoding="utf-8")


def test_a_servers_settings_lose_the_prefix_and_keep_every_value(tmp_path):
    before = ("# a comment stays\nFG_PARENT_ENV_PATH=/var/www/otherapp/.env\n"
              "FG_ENV_PATH=.env\nDATABASE_URL=\nFG_DOMAIN=old.example\n"
              "FG_API_TOKEN=tok-1\nFG_API_TOKEN=tok-2\nFG_JWT_SECRET=jwt\n"
              "PORT=9090\nFG_PORT=8080\nREDIS_URL=\nFG_EMPTY=\n"
              "ALLOW_HARD_DELETE=\nFG_ALLOW_HARD_DELETE=false\n")
    (tmp_path / ".env").write_text(before, encoding="utf-8")
    said = _bash(tmp_path, "adopt_env_file .env")
    assert "settings renamed without the FG_ prefix" in said
    after = _env(tmp_path)
    assert after == ("# a comment stays\nDATABASE_URL=\nDOMAIN=old.example\n"
                     "API_TOKEN=tok-2\nJWT_SECRET=jwt\nPORT=9090\nREDIS_URL=\nEMPTY=\n"
                     "ALLOW_HARD_DELETE=false\n")
    # the file as it was is kept, private; a second run changes nothing
    assert (tmp_path / ".env.pre-rename.bak").read_text(encoding="utf-8") == before
    assert _bash(tmp_path, "adopt_env_file .env") == ""
    assert _env(tmp_path) == after


def test_a_server_with_carriage_returns_keeps_its_values(tmp_path):
    """A CRLF file: an empty line that only looks empty after its CR still gives way
    (deploy.sh's loader strips a CR; Git for Windows' awk drops them, Linux's keeps)."""
    (tmp_path / ".env").write_bytes(b"FG_DOMAIN=crlf.example\r\nDOMAIN=\r\n")
    _bash(tmp_path, "adopt_env_file .env")
    assert (tmp_path / ".env").read_bytes().replace(b"\r", b"") == b"DOMAIN=crlf.example\n"


def test_a_server_the_former_build_never_ran_on_is_left_alone(tmp_path):
    (tmp_path / ".env").write_text("DOMAIN=new.example\n", encoding="utf-8")
    assert _bash(tmp_path, "adopt_env_file .env; adopt_env_file missing.env") == ""
    assert not (tmp_path / ".env.pre-rename.bak").exists()


def _docker_stub(tmp_path: Path, volumes: list[str]) -> Path:
    """A docker command that knows these volumes, as `docker volume inspect` answers."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "docker"
    known = " ".join(volumes)
    stub.write_text("#!/usr/bin/env bash\n"
                    f'for v in {known}; do [ "$1 $2 $3" = "volume inspect $v" ] && exit 0; done\n'
                    "exit 1\n", encoding="utf-8")
    stub.chmod(0o755)
    return bin_dir


def test_the_bundled_database_keeps_its_volume_role_and_database(tmp_path):
    server = tmp_path / "foreground"
    server.mkdir()
    (server / ".env").write_text("DOMAIN=old.example\nDATABASE_URL=\n", encoding="utf-8")
    stub = _docker_stub(tmp_path, ["foreground_fg_pgdata"])
    said = _bash(server, "adopt_bundled_db", stub)
    assert "kept the existing database: volume foreground_fg_pgdata" in said
    env = _env(server)
    for line in ("DB_VOLUME=foreground_fg_pgdata", "DB_USER=foreground", "DB_NAME=foreground",
                 "DB_PASSWORD=foreground",
                 "DATABASE_URL=postgresql://foreground:foreground@db:5432/foreground"):
        assert line + "\n" in env, (line, env)
    assert _bash(server, "adopt_bundled_db", stub) == ""  # pinned once


def test_a_server_on_its_own_database_url_keeps_it(tmp_path):
    server = tmp_path / "foreground"
    server.mkdir()
    (server / ".env").write_text("DATABASE_URL=postgresql://team@db.internal/mem\n",
                                 encoding="utf-8")
    _bash(server, "adopt_bundled_db", _docker_stub(tmp_path, ["foreground_fg_pgdata"]))
    env = _env(server)
    assert env.startswith("DATABASE_URL=postgresql://team@db.internal/mem\n")
    assert env.count("DATABASE_URL=") == 1 and "DB_VOLUME=foreground_fg_pgdata\n" in env


def test_a_fresh_server_takes_the_new_names(tmp_path):
    server = tmp_path / "foreground"
    server.mkdir()
    (server / ".env").write_text("DOMAIN=new.example\n", encoding="utf-8")
    assert _bash(server, "adopt_bundled_db", _docker_stub(tmp_path, [])) == ""
    assert _env(server) == "DOMAIN=new.example\n"
