"""deploy.sh when something goes wrong halfway: a deploy cut off, a second restore, a log that
is no longer copied, a leaked password, swap space changed by half."""

from __future__ import annotations

import gzip
import os
import re

import pytest

from tests.unit.test_deploy import BASH, REPO_ROOT as _REPO, _run_deploy_fn, _stage_checkout

pytestmark = pytest.mark.skipif(BASH is None, reason="needs bash, as deploy.sh does")


@pytest.fixture()
def checkout(tmp_path):
    return _stage_checkout(tmp_path)


def _run(checkout, body: str, **env: str):
    done = _run_deploy_fn(checkout, body, env_extra=env)
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout + done.stderr


# --------------------------------------------------------------------- the two slots

_SLOTS = """
DC=true; UPSTREAM_CONF="$PWD/upstream.conf"; mkdir -p state
printf 'ACTIVE_SLOT=blue\nRETIRE_AT=\nIMAGE_BLUE=x:one\nIMAGE_GREEN=x:two\nIMAGE_WORKER=x:one\n' > "$SLOT_STATE"
echo x:one > "$RELEASE_HISTORY"
"""


@pytest.mark.parametrize("port, live", [("8080", "blue"), ("8081", "green")])
def test_what_nginx_uses_is_live_whatever_was_written_down(checkout, port, live):
    said = _run(checkout, _SLOTS + f'render_upstream_block {port} > "$UPSTREAM_CONF"\n'
                                   'load_slot_state; echo "live is $ACTIVE_SLOT"')
    assert f"live is {live}" in said


def test_a_deploy_cut_off_after_its_switch_is_finished_by_the_next(checkout):
    said = _run(checkout, _SLOTS + """
render_upstream_block 8081 > "$UPSTREAM_CONF"
load_slot_state; finish_cut_switch
load_slot_state; echo "live is $ACTIVE_SLOT, the worker runs $IMAGE_WORKER, retire at [$RETIRE_AT]"
echo "history: $(tr '\n' ' ' < "$RELEASE_HISTORY")"; echo "the next goes to $(other_slot "$ACTIVE_SLOT")"
""")
    assert "live is green, the worker runs x:two" in said
    assert re.search(r"retire at \[\d+\]", said)  # the old one is stopped later, as after any deploy
    assert "history: x:one x:two" in said
    assert "the next goes to blue" in said


def test_nothing_is_finished_when_nothing_was_cut_off(checkout):
    said = _run(checkout, _SLOTS + """
render_upstream_block 8080 > "$UPSTREAM_CONF"; before="$(cat "$SLOT_STATE")"
load_slot_state; finish_cut_switch
[ "$before" = "$(cat "$SLOT_STATE")" ] && echo untouched
""")
    assert "untouched" in said and "cut off" not in said


def test_what_is_live_is_written_down_before_anything_slow(checkout):
    said = _run(checkout, _SLOTS + """
use_worker_image() { grep ACTIVE_SLOT "$SLOT_STATE"; grep IMAGE_WORKER "$SLOT_STATE"; }
load_slot_state; go_live green x:two
""")
    assert "ACTIVE_SLOT=green" in said and "IMAGE_WORKER=x:two" in said


# --------------------------------------------------------------------- going back in time

def _history(folder, name: str, begun: int) -> None:
    with open(folder / f"{name}.history.gz", "wb") as out:
        with gzip.GzipFile(fileobj=out, mode="wb", mtime=begun) as packed:
            packed.write(b"1\t0/3000000\tbefore 2027-01-31 14:05:00+00\n")
    os.utime(folder / f"{name}.history.gz")  # copying gives the file a new time


@pytest.mark.parametrize("until, line", [
    ("2027-01-31 14:30", "current"),       # before the first restore: only the first line has it
    ("2027-01-31 15:30", "0x00000002"),    # after it, and before the second
    ("2027-01-31 18:00", "0x0000000A"),
])
def test_a_minute_belongs_to_the_line_of_the_log_that_was_being_written_then(checkout, until, line):
    logs = checkout / "logs"
    logs.mkdir()
    _history(logs, "00000002", 1801407600)  # 2027-01-31 15:00 UTC
    _history(logs, "0000000A", 1801411200)  # 16:00
    (logs / "000000010000000000000003.gz").write_bytes(b"x")
    assert _run(checkout, f'_line_of "$PWD/logs" "{until}"').split()[-1] == line


def test_without_a_restore_before_the_line_is_the_one_the_base_was_on(checkout):
    (checkout / "logs").mkdir()
    assert _run(checkout, '_line_of "$PWD/logs" "2027-01-31 14:30"').split()[-1] == "current"


# --------------------------------------------------------------------- copies

_LOG = """
is_external_db() { return 1; }; PG_LOG_DIR="$PWD/log"; BACKUP_DIR="$PWD/backups"; mkdir -p log backups state
_database_id() { echo 77; }; outside_is_set() { return 0; }; sleep() { :; }
_send_locked() { echo "sent $2"; return "${SENDING:-0}"; }
_ask_db() { echo "$SEGMENT"; }; BUCKET_IS_OURS=1
marks() { ls state | grep done- | tr '\n' ' '; }
"""


@pytest.mark.parametrize("outside, handed, sending, marks", [
    ("", True, "0", "done-log"),
    ("x", True, "0", "done-log done-outside-log"),
    ("x", False, "0", ""),            # the database stopped copying: old pieces still go
    ("x", True, "1", "done-log"),     # copied here, and it did not leave
])
def test_a_log_that_is_no_longer_copied_or_sent_leaves_no_mark(checkout, outside, handed, sending, marks):
    new = "touch log/0001.gz log/0002.gz" if handed else "touch log/0001.gz"
    said = _run(checkout, _LOG + f"""
CLOUDFLARE_BACKUP_BUCKET="{outside}"; SEGMENT=0002; SENDING={sending}; {new}
send_log_outside; echo "marks=$(marks)"
""")
    assert re.search(rf"marks={marks} *$", said, re.M)
    assert ("sent log-" in said) is bool(outside)


def test_a_quiet_database_counts_as_sent(checkout):
    said = _run(checkout, _LOG + """
CLOUDFLARE_BACKUP_BUCKET=x; SEGMENT=0001; touch log/0001.gz; echo 0001.gz > log/.sent
send_log_outside; echo "marks=$(marks)"
""")
    assert "marks=done-log done-outside-log" in said and "sent log-" not in said


def test_there_is_something_to_go_back_to_before_the_first_change(checkout):
    asks = 'BACKUP_DIR="$PWD/b"; mkdir -p b; DC=dc; backup_base() { echo "made one"; return "$RC"; }\n'
    assert "made one" in _run(checkout, asks + "RC=0; ensure_base")
    ours = asks + "RC=0; DB_VOLUME=now; mkdir -p state; touch b/base-1.7.tar.gz; "
    assert "made one" not in _run(checkout, ours + "echo now > state/base-volume; ensure_base")
    # One of the database this server had before cannot bring back the one it has.
    assert "made one" in _run(checkout, ours + "echo before > state/base-volume; ensure_base")
    refused = _run_deploy_fn(checkout, asks + "rm -f b/base-*; RC=1; ensure_base; echo went on")
    assert refused.returncode != 0 and "went on" not in refused.stdout
    script = (checkout / "deploy.sh").read_text(encoding="utf-8")
    dump, base, change = (script.index(s) for s in (
        '"pre-migrate" strict', "    ensure_base\n", "app mayinsa-migrate\n"))
    assert dump < base < change


# --------------------------------------------------------------------- the database

def test_a_new_password_reaches_the_database_and_the_address_the_app_uses(checkout):
    env = checkout / ".env"
    env.write_text("DB_PASSWORD=fresh-1\nDATABASE_URL=postgresql://mem:old@db:5432/store\n", encoding="utf-8")
    dc = 'dc() { cat; echo " to $*"; }; DC=dc; '
    said = _run(checkout, dc + "$DC < /dev/null >/dev/null; align_db_password 2>&1; tail -n 1 .env")
    assert "DATABASE_URL=postgresql://mem:fresh-1@db:5432/store" in said
    assert "changing the database's password" in said and "fresh-1'" not in said
    assert "changing" not in _run(checkout, dc + "align_db_password")  # once is enough


@pytest.mark.parametrize("lines, words", [
    ("DB_PASSWORD=p@ss word\nDATABASE_URL=postgresql://m:p%40ss@db:5432/s\n", "stays as DATABASE_URL has it"),
    ("DB_PASSWORD=a\nDATABASE_URL=postgresql://m:b@far.example:5432/s\n", ""),
    ("DB_PASSWORD=a\n", ""),
])
def test_a_password_that_is_not_ours_to_set_is_left_alone(checkout, lines, words):
    (checkout / ".env").write_text(lines, encoding="utf-8")
    said = _run(checkout, 'dc() { echo TOUCHED >&2; }; DC=dc; align_db_password')
    assert "TOUCHED" not in said and words in said
    assert (checkout / ".env").read_text(encoding="utf-8") == lines


def test_a_database_stays_on_the_build_it_was_made_with(checkout):
    (checkout / ".env").write_text("A=1\n", encoding="utf-8")
    docker = """
dc() { echo box; }; DC=dc
docker() { case "$1 $2" in "inspect --format") echo sha256:abc ;; "image inspect") echo "pg/pg@sha256:def" ;; *) return 1 ;; esac; }
"""
    _run(checkout, docker + "pin_db_image")
    assert "DB_IMAGE=pg/pg@sha256:def" in (checkout / ".env").read_text(encoding="utf-8")
    moved = docker.replace("sha256:def", "sha256:newer")
    _run(checkout, moved + "pin_db_image")
    assert "newer" not in (checkout / ".env").read_text(encoding="utf-8")
    compose = (_REPO / "docker-compose.yml").read_text(encoding="utf-8")
    assert "image: ${DB_IMAGE:-pgvector/pgvector:pg16}" in compose


# --------------------------------------------------------------------- swap space

_SWAP = """
CRYPTTAB="$PWD/crypttab"; FSTAB="$PWD/fstab"; SWAP_FILE="$PWD/locked.swap"; touch crypttab fstab locked.swap old.swap
swapon() { [ -z "$PLAIN" ] || echo "$PLAIN file"; }; swapoff() { echo "off $1"; }; shred() { echo "shredded $4"; }
systemctl() { :; }; cryptsetup() { echo "cryptsetup $1"; }; _open_swap() { echo opened; return "${OPENS:-0}"; }
"""


def test_a_second_try_at_locking_swap_never_touches_the_swap_in_use(checkout):
    said = _run(checkout, _SWAP + """
_swap_is_locked() { return 0; }; PLAIN="$PWD/old.swap"; lock_swap
[ -f locked.swap ] && echo "still there"; cat crypttab
""")
    assert "still there" in said and "opened" not in said and "cryptsetup close" not in said
    assert "off " in said and "shredded" in said  # what was left of the plain one is finished
    assert "plain,swap,nofail" in said


@pytest.mark.parametrize("named, opens, words", [
    ("mayinsa-swap x y z", "0", "opened"), ("mayinsa-swap x y z", "1", "this server has no swap"), ("", "0", ""),
])
def test_locked_swap_that_did_not_come_back_is_opened_again(checkout, named, opens, words):
    said = _run(checkout, _SWAP + f"""
_swap_is_locked() {{ return 1; }}; PLAIN=""; OPENS={opens}; echo "{named}" > crypttab; lock_swap
""")
    assert words in said
    assert ("opened" in said) is bool(named)
