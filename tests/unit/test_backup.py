"""Unit tests for deploy/backup.sh: what may leave the server, when copies expire, and
what counts as a restored database."""

from __future__ import annotations

import gzip
import os
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(BASH is None, reason="needs bash, as deploy.sh does")

# age only marks what it locked and opens it with the same key, and rclone keeps the bucket in a folder.
TOOLS = r"""
_log_line() { :; }
ensure_installed() { :; }
sleep() { :; }
_ask_db() { case "$3" in *system_identifier*) echo 7301 ;; *) return 1 ;; esac; }
age() {
  local key; key="$(<"$3")"
  case "$1" in
    -e) { echo "locked for ${key}"; cat "$6"; } > "$5" ;;
    -d) [ "$(head -n 1 "$6" | tr -d '\0')" = "locked for ${key}" ] && tail -n +2 "$6" > "$5" ;;
  esac
}
_there() { echo "${1/#outside:box/$W/outside}"; }
rclone() {
  case "$1" in
    copyto) local from to; from="$(_there "${*: -2:1}")"; to="$(_there "${*: -1}")"; mkdir -p "$(dirname "$to")"; cp "$from" "$to" ;;
    lsf) (cd "$(_there "${*: -1}")" && find . $([[ " $* " == *" -R "* ]] || echo "-maxdepth 1") -type f | sed 's|^\./||' \
           | if [[ "$*" == *--include* ]]; then grep "^$(sed 's|.*--include /\([^ ]*/\).*|\1|' <<<"$*")" || true; else cat; fi) ;;
    cat) cat "$(_there "$4")${3}" 2>/dev/null || true ;;
    copy) local name; while read -r name; do mkdir -p "$5/${name%/*}"; cp "$(_there "$4")/${name}" "$5/${name}"; done < "$3" ;;
    deletefile) rm "$(_there "$2")" ;;
  esac
}
"""
BUCKET = {"CLOUDFLARE_BACKUP_BUCKET": "box", "CLOUDFLARE_BACKUP_ENDPOINT": "https://1234.r2.cloudflarestorage.com",
          "CLOUDFLARE_BACKUP_ACCESS_KEY_ID": "KEY-ID", "CLOUDFLARE_BACKUP_SECRET_ACCESS_KEY": "SECRET+/="}


@pytest.fixture()
def run(tmp_path):
    for folder in ("outside", "backups", "state", "log"):
        (tmp_path / folder).mkdir()

    def call(body: str, **settings: str) -> subprocess.CompletedProcess[str]:
        root = tmp_path.as_posix()
        env = {**os.environ, "W": root, "STATE_DIR": f"{root}/state",
               "BACKUP_DIR": f"{root}/backups", "DEPLOY_LOG": f"{root}/deploy.log",
               "PG_LOG_DIR": f"{root}/log", "SITE_NAME": "mayinsa",
               **BUCKET, "BACKUP_KEY": "AGE-SECRET-KEY-1", **settings}
        here = REPO_ROOT.as_posix()
        script = (f"set -Eeuo pipefail\ncd '{here}'\n"
                  f"source <(sed 's|^SCRIPTS_DIR=.*|SCRIPTS_DIR=\"{here}\"|; /^main \"\\$@\"/d' "
                  "deploy.sh)\n" + TOOLS + body + "\n")
        return subprocess.run([BASH, "-c", script], cwd=REPO_ROOT, env=env,
                              capture_output=True, text=True, timeout=60)

    return call


def _dump(tmp_path: Path) -> str:
    dump = tmp_path / "backups" / "daily-20261214-023000.sql"
    dump.write_text("-- the whole memory\n", encoding="utf-8", newline="\n")
    return dump.as_posix()


def test_a_backup_leaves_locked_and_stays_here_too(run, tmp_path):
    dump = _dump(tmp_path)
    done = run(f'send_outside "{dump}"')
    assert done.returncode == 0, done.stderr
    sent = tmp_path / "outside" / "daily" / "daily-20261214-023000.sql.gz.age"
    assert sent.read_bytes().startswith(b"locked for AGE-SECRET-KEY-1\n")
    assert b"the whole memory" not in sent.read_bytes()
    assert sorted(p.name for p in (tmp_path / "backups").iterdir()) == ["daily-20261214-023000.sql"]
    assert (tmp_path / "state" / "done-outside").exists()


@pytest.mark.parametrize("settings, said", [
    ({"BACKUP_KEY": ""}, "Missing in .env: BACKUP_KEY."),
    ({"CLOUDFLARE_BACKUP_ENDPOINT": "", "BACKUP_KEY": ""}, "Missing in .env: CLOUDFLARE_BACKUP_ENDPOINT, BACKUP_KEY."),
])
def test_without_a_key_or_a_place_nothing_leaves_and_it_says_so(run, tmp_path, settings, said):
    done = run(f'send_outside "{_dump(tmp_path)}" || true', **settings)
    assert done.returncode == 0 and said in done.stderr
    assert list((tmp_path / "outside").iterdir()) == []
    assert not (tmp_path / "state" / "done-outside").exists()


def test_a_backup_that_cannot_be_locked_is_not_sent(run, tmp_path):
    done = run(f'age() {{ return 1; }}\nsend_outside "{_dump(tmp_path)}" || echo refused')
    assert "refused" in done.stdout and "could not lock" in done.stderr
    assert [p.name for p in (tmp_path / "outside").iterdir()] == ["server.txt"]


def test_each_piece_of_the_log_is_sent_once(run, tmp_path):
    log = tmp_path / "log"
    for name in ("000000010000000000000001.gz", "000000010000000000000002.gz"):
        (log / name).write_bytes(b"x")
    (log / "000000010000000000000003.tmp").write_bytes(b"half written")
    assert run("send_log_outside; send_log_outside").returncode == 0
    [bundle] = (tmp_path / "outside" / "log").iterdir()
    assert bundle.name.split(".")[1:] == ["7301", "tar", "age"]  # the database it belongs to
    assert (log / ".sent").read_text(encoding="utf-8").split() == [
        "000000010000000000000001.gz", "000000010000000000000002.gz"]


def test_the_log_still_leaves_when_the_database_is_down(run, tmp_path):
    log = tmp_path / "log"
    (log / "000000010000000000000001.gz").write_bytes(b"x")
    (log / ".id").write_text("7301\n", encoding="utf-8", newline="\n")
    assert run("_ask_db() { return 1; }\nsend_log_outside").returncode == 0
    [bundle] = (tmp_path / "outside" / "log").iterdir()
    assert ".7301." in bundle.name


def test_a_piece_of_the_log_that_could_not_be_sent_is_sent_next_time(run, tmp_path):
    (tmp_path / "log" / "000000010000000000000001.gz").write_bytes(b"x")
    run("rclone() { return 1; }\nsend_log_outside")
    assert (tmp_path / "log" / ".sent").read_text(encoding="utf-8") == ""
    run("send_log_outside")
    assert len(list((tmp_path / "outside" / "log").iterdir())) == 1


def test_a_second_server_never_writes_into_the_first_ones_bucket(run, tmp_path):
    dump, outside = _dump(tmp_path), tmp_path / "outside"
    assert run(f'send_outside "{dump}"').returncode == 0
    mark = (outside / "server.txt").read_text(encoding="utf-8")
    before = {p: p.read_bytes() for p in outside.rglob("*") if p.is_file()}
    (tmp_path / "state" / "server-number").unlink()  # as on another machine with the same .env
    (tmp_path / "log" / "000000010000000000000001.gz").write_bytes(b"x")
    done = run(f'send_outside "{dump}" || echo refused\nsend_log_outside || echo refused\n'
               "send_settings_outside\nexpire_outside")
    assert done.stdout.count("refused") == 2
    assert f"the server {mark.split()[1]} keeps its backups in box" in done.stderr
    assert {p: p.read_bytes() for p in outside.rglob("*") if p.is_file()} == before
    assert "could not" not in done.stderr


def test_a_bucket_without_a_mark_stays_with_the_database_in_it(run, tmp_path):
    base = tmp_path / "outside" / "base"
    base.mkdir()
    (base / "base-20260101-023000.7301.tar.gz.age").write_bytes(b"x")
    assert run(f'send_outside "{_dump(tmp_path)}"').returncode == 0
    (tmp_path / "outside" / "server.txt").unlink()
    done = run('_ask_db() { echo 9999; }\n' + f'send_outside "{_dump(tmp_path)}" || echo refused')
    assert "refused" in done.stdout and "holds the backups of another database" in done.stderr
    assert not (tmp_path / "outside" / "server.txt").exists()


def test_a_bucket_that_cannot_be_read_is_nobodys_to_take(run, tmp_path):
    done = run(f'rclone() {{ [ "$1" != cat ]; }}\nsend_outside "{_dump(tmp_path)}" || echo refused')
    assert "refused" in done.stdout and "box cannot be read" in done.stderr


def test_what_could_not_be_packed_is_not_sent(run, tmp_path):
    (tmp_path / "log" / "000000010000000000000001.gz").write_bytes(b"x")
    done = run('gzip() { head -c 5; return 1; }\ntar() { echo half; return 1; }\n'
               f'send_outside "{_dump(tmp_path)}" || echo refused\nsend_log_outside || echo refused\n'
               "send_settings_outside || echo refused")
    assert done.stdout.count("refused") == 3 and done.stderr.count("could not pack") == 3
    assert [p.name for p in (tmp_path / "outside").rglob("*") if p.is_file()] == ["server.txt"]
    assert (tmp_path / "log" / ".sent").read_text(encoding="utf-8") == ""


def test_the_log_stays_as_long_as_the_oldest_base_it_belongs_to(run, tmp_path):
    for kind in ("base", "log"):
        (tmp_path / "outside" / kind).mkdir()
    end = {"base": "7301.tar.gz.age", "log": "7301.tar.age"}
    names = [f"{kind}/{kind}-202001{day:02}-023000.{end[kind]}" for kind in end for day in range(1, 9)]
    for name in names:
        (tmp_path / "outside" / name).write_bytes(b"x")
    assert run("expire_outside").returncode == 0
    left = sorted(p.name for p in (tmp_path / "outside" / "log").iterdir())
    assert left == [f"log-202001{day:02}-023000.7301.tar.age" for day in (6, 7, 8)]  # the bases kept
    for name in (*names[8:11], "log/log-20200107-120000.7301.tar.age"):
        (tmp_path / "outside" / name).write_bytes(b"x")
    assert run("expire_outside").returncode == 0
    left = sorted(p.name for p in (tmp_path / "outside" / "log").iterdir())
    assert "log-20200106-023000.7301.tar.age" in left and "log-20200103-023000.7301.tar.age" not in left


def test_a_new_base_is_made_when_the_database_is_another_one(run, tmp_path):
    (tmp_path / "backups" / "base-20261214-023000.7301.tar.gz").write_bytes(b"files")
    body = 'backup_base() { echo "a new base"; echo "$DB_VOLUME" > "$STATE_DIR/base-volume"; }\nensure_base; ensure_base'
    for volume in ("mayinsa_one", "mayinsa_two", "mayinsa_one"):  # the last one: a restore undone
        assert run(body, DB_VOLUME=volume).stdout.count("a new base") == 1


def test_copies_outside_expire_but_never_the_newest_three_of_a_kind(run, tmp_path):
    outside = tmp_path / "outside"
    old = [f"base/base-202001{day:02}-023000.7301.tar.gz.age" for day in range(1, 6)]
    fresh = "daily/daily-20990101-023000.sql.gz.age"
    dailies = [f"daily/daily-202001{day:02}-023000.sql.gz.age" for day in range(1, 4)]
    for folder in ("base", "daily"):
        (outside / folder).mkdir()
    for name in (*old, *dailies, fresh, "somebody-elses-file.txt"):
        (outside / name).write_bytes(b"x")
    done = run("expire_outside")
    assert done.returncode == 0, done.stderr
    assert done.stderr == ""  # no copies of one kind yet is nothing to report
    assert sorted(p.relative_to(outside).as_posix() for p in outside.rglob("*.*")) == sorted(
        [*old[2:], *dailies[1:], fresh, "somebody-elses-file.txt", "server.txt"])


def test_each_kind_has_a_folder_of_its_own(run):
    names = ("base-20260101-023000.7301.tar.gz", "daily-20260101-023000.sql.gz", "log-20260101-023000.7301.tar",
             "pre-migrate-20260101-023000.sql.gz", "settings-20260101-023000.tar")
    done = run("use_bucket\n" + "\n".join(f"_outside_path {name}" for name in names))
    assert [line.split("/")[1] for line in done.stdout.split()] == [
        "base", "daily", "log", "pre-migrate", "settings"]


CONNECT = r"""
is_external_db() { return 1; }
nightly_backup() { echo "first backup"; }
age-keygen() { echo "Public key: age1abc" >&2; printf '# created\n# public key: age1abc\nAGE-SECRET-KEY-NEW\n'; }
"""


@pytest.fixture()
def server(run, tmp_path):
    """A checkout with an .env of its own; the settings are read from it, as deploy.sh does."""
    project = tmp_path / "project"
    project.mkdir()
    empty = {name: "" for name in (*BUCKET, "BACKUP_KEY")}

    def call(body: str, env_file: dict[str, str]) -> subprocess.CompletedProcess[str]:
        text = "".join(f"{key}={value}\n" for key, value in env_file.items())
        (project / ".env").write_text(text, encoding="utf-8", newline="\n")
        return run(f"{CONNECT}load_env_file .env\n{body}", DEPLOY_PROJECT_DIR=project.as_posix(), **empty)

    call.env = lambda: dict(line.split("=", 1) for line in (project / ".env").read_text(encoding="utf-8").splitlines())
    return call


def test_a_server_is_connected_with_what_env_says_and_makes_its_own_key(server):
    done = server("connect_backups", {"DOMAIN": "example.com", **BUCKET})
    assert done.returncode == 0, done.stderr
    assert "first backup" in done.stdout and "keep a copy of the five lines" in done.stdout
    assert server.env() == {"DOMAIN": "example.com", **BUCKET, "BACKUP_KEY": "AGE-SECRET-KEY-NEW"}
    assert "SECRET+/=" not in done.stdout + done.stderr and "AGE-SECRET" not in done.stdout + done.stderr


def test_a_key_that_is_there_is_never_replaced(server):
    settings = {**BUCKET, "BACKUP_KEY": "AGE-SECRET-KEY-1"}
    done = server("connect_backups", settings)
    assert done.returncode == 0, done.stderr
    assert server.env() == settings


@pytest.mark.parametrize("change, body, said", [
    ({"CLOUDFLARE_BACKUP_BUCKET": ""}, "", "fill in these lines in .env first: CLOUDFLARE_BACKUP_BUCKET "),
    ({"CLOUDFLARE_BACKUP_SECRET_ACCESS_KEY": ""}, "", "first: CLOUDFLARE_BACKUP_SECRET_ACCESS_KEY "),
    ({}, "rclone() { return 1; }", "the bucket did not take it"),
    ({}, 'rclone() { [[ "$*" == *--retries* ]] || return 1; }', "not read back"),
])
def test_what_does_not_work_is_said_and_no_backup_is_claimed(server, change, body, said):
    done = server(f"{body}\nconnect_backups", {**BUCKET, **change})
    assert done.returncode != 0 and said in done.stderr
    assert "first backup" not in done.stdout and "done" not in done.stdout


@pytest.mark.parametrize("address", [
    "https://1234.r2.cloudflarestorage.com", "https://1234.r2.cloudflarestorage.com/",
    "https://1234.r2.cloudflarestorage.com/box"])  # Cloudflare shows it with and without the bucket
def test_the_address_works_in_every_form_cloudflare_shows(run, address):
    done = run('use_bucket; echo "$OUTSIDE $RCLONE_CONFIG_OUTSIDE_PROVIDER $RCLONE_CONFIG_OUTSIDE_ENDPOINT "'
               '"$RCLONE_CONFIG_OUTSIDE_NO_HEAD"',
               CLOUDFLARE_BACKUP_ENDPOINT=address)
    assert done.stdout.split() == ["outside:box", "Cloudflare", "https://1234.r2.cloudflarestorage.com", "true"]


def test_a_new_server_gets_everything_back_from_five_lines(server, tmp_path):
    lost = {"DOMAIN": "example.com", "DB_PASSWORD": "old", **BUCKET, "BACKUP_KEY": "AGE-SECRET-KEY-1"}
    assert server("send_settings_outside", lost).returncode == 0
    five = {**BUCKET, "CLOUDFLARE_BACKUP_ACCESS_KEY_ID": "NEWER-ID", "BACKUP_KEY": "AGE-SECRET-KEY-1"}
    done = server("bring_settings_back", five)
    assert done.returncode == 0, done.stderr
    assert server.env() == {**lost, "CLOUDFLARE_BACKUP_ACCESS_KEY_ID": "NEWER-ID"}


def test_a_new_server_with_the_wrong_key_says_so_and_keeps_its_env(server):
    assert server("send_settings_outside", {**BUCKET, "BACKUP_KEY": "AGE-SECRET-KEY-1"}).returncode == 0
    wrong = {**BUCKET, "BACKUP_KEY": "AGE-SECRET-KEY-2"}
    done = server("bring_settings_back", wrong)
    assert done.returncode != 0 and "BACKUP_KEY in .env does not open" in done.stderr
    assert server.env() == wrong


def test_the_app_never_holds_the_keys_to_the_backups():
    """.env goes into the app whole, so each service that reads it blanks these."""
    services = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8").split("env_file:")[1:]
    assert len(services) == 2
    for service in services:
        for name in ("CLOUDFLARE_BACKUP_ACCESS_KEY_ID", "CLOUDFLARE_BACKUP_SECRET_ACCESS_KEY", "BACKUP_KEY"):
            assert f'{name}: ""' in service


EMPTY = r"""
is_external_db() { return 1; }
docker() { return 1; }
refuse_to_begin_empty && echo "begins"
"""


def test_a_new_server_never_begins_empty_beside_the_backups_of_a_lost_one(run, tmp_path):
    assert "begins" in run(EMPTY).stdout  # nothing in the bucket yet
    assert "begins" in run(EMPTY, CLOUDFLARE_BACKUP_BUCKET="").stdout
    (tmp_path / "outside" / "base").mkdir()
    (tmp_path / "outside" / "base" / "base-20260101-023000.7301.tar.gz.age").write_bytes(b"x")
    done = run(EMPTY)
    assert done.returncode != 0 and "./deploy.sh --restore outside" in done.stderr
    assert "begins" in run(EMPTY.replace("return 1; }\nrefuse", "return 0; }\nrefuse")).stdout  # it has one
    away = run("rclone() { return 1; }\n" + EMPTY)
    assert away.returncode != 0 and "cannot be read" in away.stderr


GATHER = r"""
_gather outside "$W/work"
echo "BASE=$BASE"; ls "$W/work/in" "$W/work/log"; echo "WANTED"; cat "$W/work/wanted"
"""


@pytest.fixture()
def bucket(tmp_path):
    """Two full backups of one database, and three pieces of its log."""
    for kind in ("base", "log"):
        (tmp_path / "outside" / kind).mkdir()

    def put(kind: str, stamp: str, number: str = "7301") -> None:
        packed = tmp_path / "packed"
        with tarfile.open(packed, "w") as tar:
            (tmp_path / f"{stamp}.gz").write_bytes(b"x")
            tar.add(tmp_path / f"{stamp}.gz", arcname=f"{stamp}.gz")
        name = f"{kind}-{stamp}.{number}.tar{'.gz' if kind == 'base' else ''}.age"
        (tmp_path / "outside" / kind / name).write_bytes(
            b"locked for AGE-SECRET-KEY-1\n" + packed.read_bytes())

    for stamp in ("20260101-020000", "20260102-020000"):
        put("base", stamp)
    for stamp in ("20260101-030000", "20260101-230000", "20260102-030000"):
        put("log", stamp)
    return put


def test_only_what_the_restore_needs_is_downloaded(run, bucket):
    done = run(GATHER)
    assert done.returncode == 0, done.stderr
    assert "BASE=base-20260102-020000.7301.tar.gz.age" in done.stdout
    assert done.stdout.split("WANTED")[1].split() == [
        "base/base-20260102-020000.7301.tar.gz.age", "log/log-20260102-030000.7301.tar.age"]
    assert "20260102-030000.gz" in done.stdout and "20260101-230000.gz" not in done.stdout


def test_an_earlier_minute_begins_with_the_backup_before_it(run, bucket):
    done = run('RESTORE_UNTIL="2026-01-01 12:00"\n' + GATHER)
    assert "BASE=base-20260101-020000.7301.tar.gz.age" in done.stdout
    assert "20260101-230000.gz" in done.stdout


def test_backups_of_two_databases_are_never_mixed_up(run, bucket):
    bucket("base", "20260103-020000", "9999")
    done = run(GATHER)
    assert done.returncode != 0 and "say which one: --database <its number>" in done.stderr
    assert "7301, last copied 20260102-020000" in done.stderr
    assert "9999, last copied 20260103-020000" in done.stderr
    done = run("RESTORE_DATABASE=7301\n" + GATHER)
    assert "BASE=base-20260102-020000.7301.tar.gz.age" in done.stdout


CHECK = {"shape": "table fg_memories row-security=true/true rights=a", "before": "fg_memories 10",
         "after": "fg_memories 12"}


@pytest.mark.parametrize("shape, counts, passes, said", [
    (CHECK["shape"], "fg_memories 11", True, ""),
    (CHECK["shape"], "fg_memories 9", False, "9 rows restored, 10 to 12 expected"),
    (CHECK["shape"], "fg_memories 13", False, "13 rows restored"),
    (CHECK["shape"], "", False, "no tables were restored"),
    ("table fg_memories row-security=false/false rights=a", "fg_memories 11", False,
     "not built like the database"),
])
def test_what_counts_as_restored(run, tmp_path, shape, counts, passes, said):
    check = tmp_path / "check"
    check.mkdir()
    for name, text in CHECK.items():
        (check / name).write_text(text + "\n", encoding="utf-8", newline="\n")
    done = run('_describe_db() { if [ "$3" = shape ]; then echo "$SHAPE" > "$4"; '
               'else printf "%s" "$COUNTS" > "$4"; fi; }\n'
               f'compare_restored dc copy "{check.as_posix()}" && echo passed || echo failed',
               SHAPE=shape, COUNTS=counts and counts + "\n")
    assert ("passed" in done.stdout) is passes, done.stderr
    assert said in done.stderr


# A database whose files unpack, and whose log ends before the minute asked for.
SERVER = r"""
is_external_db() { return 1; }
chown() { :; }
docker() { case "$1" in info) echo / ;; *) echo "docker $*" >> "$W/calls" ;; esac; }
upsert_env_var() { echo "$1=$2" >> "$W/calls"; }
ensure_log_copy() { :; }
_start_app() { echo "app started" >> "$W/calls"; }
dc() {
  case "$1" in
    run) cat > /dev/null ;;
    ps) echo restarting ;;
    up) echo "on ${DB_VOLUME}" >> "$W/calls" ;;
    logs) echo "FATAL:  recovery ended before configured recovery target was reached" ;;
    *) echo "dc $*" >> "$W/calls" ;;
  esac
}
DC=dc; RESTORE_FROM="$BACKUP_DIR"; RESTORE_UNTIL="2026-12-31 00:00"
"""


def test_a_restore_that_cannot_be_done_puts_the_database_from_before_back(run, tmp_path):
    (tmp_path / "backups" / "base-20261214-023000.7301.tar.gz").write_bytes(gzip.compress(b"files"))
    (tmp_path / "backups" / "restoring.Ab12Cd").mkdir()  # one that was cut off, unlocked files in it
    done = run(SERVER + "restore_database", DB_VOLUME="mayinsa_before")
    assert done.returncode != 0
    assert "ends before 2026-12-31 00:00" in done.stdout and "nothing was restored" in done.stdout
    calls = (tmp_path / "calls").read_text(encoding="utf-8").splitlines()
    volumes = [line.removeprefix("on ") for line in calls if line.startswith("on ")]
    assert not any(line.startswith("DB_VOLUME=") for line in calls)  # .env named the right one all along
    assert not (tmp_path / "state" / "restoring").exists()
    assert len(volumes) == 2 and volumes[0] != "mayinsa_before" and volumes[1] == "mayinsa_before"
    assert f"docker volume rm {volumes[0]}" in calls and calls[-1] == "app started"
    assert not any(line == "docker volume rm mayinsa_before" for line in calls)
    assert [p.name for p in (tmp_path / "backups").iterdir() if p.name not in ("log", "restore.log")] == [
        "base-20261214-023000.7301.tar.gz"]
    assert [p.name for p in (tmp_path / "backups" / "log").iterdir()] == ["mayinsa_before"]


def test_a_restore_without_a_full_backup_says_only_that(run, tmp_path):
    done = run(f'RESTORE_FROM="{(tmp_path / "backups").as_posix()}"; RESTORE_UNTIL=""; restore_database')
    assert done.returncode != 0 and "there is no full backup in " in done.stdout
    assert "deploy failed at line" not in done.stdout + done.stderr
