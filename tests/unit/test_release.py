"""Unit tests for deploy/release.sh: the two slots, the switch, and the way back.

The real functions run against a pretend server: docker, nginx, curl and the clock are
shell functions that keep its state in files, so each test reads as what happened to it.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from mayinsa.core import agent_keys

REPO_ROOT = Path(__file__).resolve().parents[2]
BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(BASH is None, reason="needs bash, as deploy.sh does")

# up/<service>: the image it runs. workers/<service>: its processes. broken: images that
# never become ready. unreachable: images the site cannot be reached through. proxied:
# images that fail only requests that carry what nginx adds. unreadable: images that fail when
# they look a key up. by-hand/<service>: Docker takes
# it for stopped by hand, as it does after any `docker kill`. made/<service>: it exists.
# Written with the shell's own commands: starting a program takes long on Windows.
WORLD = r"""
_show() { [ ! -s "$1" ] || printf '%s\n' "$(<"$1")"; }
_listed() { local all; all="$(<"$2")"; [[ $'\n'"$all"$'\n' == *$'\n'"$1"$'\n'* ]]; }
_log_line() { :; }
docker() {
  case "$1" in
    compose) shift 5; _compose "$@" ;;
    exec) if [ "$3" = cat ]; then _show "$W/workers/$2"; return; fi
          [[ "$5" != "kill -s TTIN 1 && "* ]] || echo "grow $2" >> "$W/calls"
          set -- "$2" "${5##*echo }"; echo "${2%% *}" > "$W/workers/$1" ;;
    kill) echo "kill $3 $4" >> "$W/calls"; : > "$W/by-hand/$4" ;;
    images) _show "$W/images" ;;
    rmi) echo "rmi $2" >> "$W/calls" ;;
    tag) echo "tag $2 $3" >> "$W/calls" ;;
    inspect) echo sha256:old ;;
  esac
}
_compose() {
  local verb="$1" service="${!#}"
  case "$verb" in
    up) case "$service" in
          app) echo "$IMAGE_BLUE" > "$W/up/app" ;;
          app-green) echo "$IMAGE_GREEN" > "$W/up/app-green" ;;
          compactor) echo "$IMAGE_WORKER" > "$W/up/compactor"; return 0 ;;
        esac
        rm -f "$W/by-hand/$service"; cp "$W/up/$service" "$W/made/$service"
        echo "$START_WORKERS" > "$W/workers/$service"; echo "start $service" >> "$W/calls" ;;
    start) cp "$W/made/$service" "$W/up/$service"; rm -f "$W/by-hand/$service"; echo "again $service" >> "$W/calls" ;;
    stop) rm -f "$W/up/$service"; : > "$W/by-hand/$service"; echo "stop $service" >> "$W/calls" ;;
    ps) if [ "$2" = -aq ]; then [ ! -f "$W/made/$service" ] || echo "$service"
        else [ ! -f "$W/up/$service" ] || echo "$service"; fi ;;
    exec) _show "$W/steps" ;;
  esac
}
_find_image() { # sets image to what runs on the port named in $1
  image=""
  case "$1" in *:8080*) [ ! -f "$W/up/app" ] || read -r image < "$W/up/app" ;;
               *:8081*) [ ! -f "$W/up/app-green" ] || read -r image < "$W/up/app-green" ;; esac
}
curl() {
  local url="${!#}" image
  case "$url" in
    https://*|http://mayinsa.test*)
      if [ -f "$W/old_workers" ]; then _find_image "$(<"$W/old_workers")"; else _find_image "$(_show "$W/served")"; fi
      [ -n "$image" ] && ! _listed "$image" "$W/unreachable" && echo '{"status":"ok"}' ;;
    */ready) _find_image "$url"
      if [ -z "$image" ] || _listed "$image" "$W/broken"; then printf '\n503'
      else printf '{"release":"%s"}\n200' "${image#*:}"; fi ;;
    */health) _find_image "$url"
      ! { [[ "$*" == *X-Forwarded-For* ]] && _listed "$image" "$W/proxied"; } && echo '{"status":"ok"}' ;;
    */login) printf 200 ;;
    */v1/projects) printf 401 ;;
    */mcp/) if [[ "$*" == *"$MADE_UP_KEY"* ]]; then _find_image "$url"; echo "made-up key" >> "$W/calls"
        if _listed "$image" "$W/unreadable"; then printf 503; else printf 401; fi
      else read -r _; echo '{"result":{}}'; fi ;;
  esac
}
nginx() { :; }
# As the real one: after a reload its old workers go on answering, with the old settings,
# until somebody has looked for them three times.
systemctl() {
  echo "$*" >> "$W/calls"
  [ ! -f "$W/served" ] || { echo "$(<"$W/served")" > "$W/old_workers"; echo 3 > "$W/looks"; }
  echo "$(<"$UPSTREAM_CONF")" > "$W/served"
}
pgrep() {
  local n=0
  [ ! -f "$W/old_workers" ] || { n="$(<"$W/looks")"; n=$((n - 1)); echo "$n" > "$W/looks"; }
  if [ "$n" -gt 0 ]; then echo 100; return; fi
  if [ -f "$W/old_workers" ]; then rm -f "$W/old_workers"; echo 200; else echo 100; fi
}
sleep() { :; }
date() { if [ "$1" = +%s ]; then _show "$W/now"; else echo 2027-01-01T00:00:00Z; fi; }
restart_machine() { # Docker starts what ran, except what it takes for stopped by hand
  local file; for file in "$W"/by-hand/*; do rm -f "$W/up/${file##*/}"; done
}
provision_edge() { # as the real one: it reloads nginx only when it had something to set up
  echo provision >> "$W/calls"
  [ -f "$UPSTREAM_CONF" ] || write_upstream "${ACTIVE_SLOT:-blue}"
  [ -f "$W/served" ] || echo "$(<"$UPSTREAM_CONF")" > "$W/served"
}
release() { load_slot_state; NEW_IMAGE="mayinsa:$1"; deploy_release; }
"""


class Server:
    def __init__(self, root: Path) -> None:
        self.root = root
        for folder in ("up", "made", "by-hand", "workers", "state", "backups"):
            (root / folder).mkdir(parents=True)
        for name in ("broken", "unreachable", "proxied", "unreadable", "images", "steps", "calls"):
            (root / name).write_text("", encoding="utf-8")
        (root / "now").write_text("1000\n", encoding="utf-8", newline="\n")
        (root / "meminfo").write_text("MemTotal: 979000 kB\n", encoding="utf-8", newline="\n")

    def put(self, name: str, *lines: str) -> None:
        (self.root / name).write_text("".join(f"{x}\n" for x in lines), encoding="utf-8",
                                      newline="\n")

    def text(self, name: str) -> str:
        path = self.root / name
        return path.read_text(encoding="utf-8").strip() if path.exists() else ""

    def run(self, body: str, **settings: str) -> subprocess.CompletedProcess[str]:
        root = self.root.as_posix()
        env = {**os.environ, "W": root, "STATE_DIR": f"{root}/state", "MEMINFO": f"{root}/meminfo",
               "UPSTREAM_CONF": f"{root}/upstream.conf", "DEPLOY_LOG": f"{root}/deploy.log",
               "BACKUP_DIR": f"{root}/backups", "SITE_NAME": "mayinsa", "DOMAIN": "mayinsa.test", "API_TOKEN": "t",
               "UVICORN_WORKERS": "2", "HEALTH_RETRIES": "2", "RELEASE_IMAGE": "", **settings}
        here = REPO_ROOT.as_posix()
        script = (f"set -Eeuo pipefail\ncd '{here}'\n"
                  f"source <(sed 's|^SCRIPTS_DIR=.*|SCRIPTS_DIR=\"{here}\"|; /^main \"\\$@\"/d' "
                  "deploy.sh)\n" + WORLD + body + "\n")
        return subprocess.run([BASH, "-c", script], cwd=REPO_ROOT, env=env,
                              capture_output=True, text=True, timeout=60)

    def ok(self, body: str, **settings: str) -> str:
        done = self.run(body, **settings)
        assert done.returncode == 0, done.stdout + done.stderr
        return done.stdout + done.stderr

    def refused(self, body: str, **settings: str) -> str:
        done = self.run(body, **settings)
        assert done.returncode != 0, done.stdout + done.stderr
        return done.stdout + done.stderr

    @property
    def live(self) -> str:
        """The image a visitor meets: nginx goes by what it last read, not by its file."""
        port = "8081" if ":8081;" in self.text("served") else "8080"
        return self.text("up/app-green" if port == "8081" else "up/app")

    @property
    def history(self) -> list[str]:
        return self.text("state/releases").split()


@pytest.fixture()
def server(tmp_path) -> Server:
    return Server(tmp_path / "server")


def test_a_release_starts_beside_the_live_one_and_the_old_one_stops_later(server):
    server.ok("release one")
    assert server.live == "mayinsa:one"
    assert server.text("workers/app") == "2"  # alone on the server, so all of them at once

    server.ok("release two")
    assert server.live == "mayinsa:two" and server.text("up/app") == "mayinsa:one"
    assert server.text("up/compactor") == "mayinsa:two"
    assert server.text("workers/app-green") == "1"  # two copies on a small server

    server.put("now", "1599")
    server.ok("retire_old_slot")
    assert server.text("up/app") == "mayinsa:one"  # not a second early
    server.put("now", "1600")
    server.ok("retire_old_slot")
    assert server.text("up/app") == "" and server.live == "mayinsa:two"
    assert server.text("workers/app-green") == "2"
    assert server.text("calls").count("grow app-green") == 1

    server.put("calls")
    server.ok("retire_old_slot")
    assert server.text("calls") == ""  # done once
    assert server.history == ["mayinsa:one", "mayinsa:two"]


def test_a_server_that_lost_its_notes_sends_visitors_to_the_app_that_runs(server):
    server.ok("release one")
    server.ok("release two")
    assert ":8081;" in server.text("served")
    for path in (*(server.root / "up").iterdir(), *(server.root / "state").iterdir()):
        path.unlink()  # restored onto a machine whose nginx stayed as it was
    server.ok("release three")
    assert server.live == "mayinsa:three" and ":8080;" in server.text("served")


def test_the_live_app_comes_back_when_the_machine_restarts(server):
    server.ok("release one")
    server.ok("release two")
    server.put("now", "1600")
    server.ok("retire_old_slot")
    server.ok("restart_machine")
    assert server.live == "mayinsa:two" and server.text("up/app") == ""


def test_a_live_app_that_is_stopped_is_started_within_a_minute(server):
    server.ok("release one")
    server.ok("release two")
    server.put("calls")
    server.ok("start_live_slot")
    assert server.text("calls") == ""  # it runs: nothing to do

    server.ok("docker compose a b c d stop app-green\nstart_live_slot")
    assert server.live == "mayinsa:two"
    assert server.text("calls").splitlines() == ["stop app-green", "again app-green"]

    (server.root / "up" / "app-green").unlink()
    (server.root / "made" / "app-green").unlink()  # taken down on purpose
    server.put("calls")
    server.ok("start_live_slot")
    assert server.live == "" and server.text("calls") == ""


def test_the_app_is_not_started_on_a_database_whose_restore_was_cut_off(server):
    server.ok("release one")
    (server.root / "state" / "restoring").touch()
    said = server.ok("docker compose a b c d stop app\nstart_live_slot")
    assert server.live == "" and "a restore was cut off" in said


def test_the_check_each_minute_looks_at_the_live_app():
    heal = (REPO_ROOT / "deploy.sh").read_text(encoding="utf-8").split("\n    heal)\n")[1]
    steps = [line.strip() for line in heal.split(";;")[0].splitlines()]
    assert steps.index("start_live_slot") < steps.index("retire_old_slot")
    assert steps.index("acquire_deploy_lock quiet") < steps.index("start_live_slot")


def test_a_large_server_starts_every_process_at_once(server):
    server.put("meminfo", "MemTotal: 8000000 kB")
    server.ok("release one")
    server.ok("release two")
    assert server.text("workers/app-green") == "2"


def test_a_broken_release_never_gets_a_visitor(server):
    server.ok("release one")
    before = server.text("upstream.conf")
    server.put("broken", "mayinsa:two")
    said = server.refused("release two")
    assert "The live release was not touched" in said
    assert server.live == "mayinsa:one" and server.text("upstream.conf") == before
    assert server.text("up/app-green") == "" and server.history == ["mayinsa:one"]
    server.put("now", "999999")
    server.ok("retire_old_slot")
    assert server.live == "mayinsa:one"

    server.ok("release three")  # and the next good one goes out as usual
    assert server.live == "mayinsa:three"


def test_a_hosted_server_is_tried_with_a_key_nobody_has(server):
    """Its own token opens no locked account, and using it would alarm the person it belongs to."""
    made_up = server.ok('echo "$MADE_UP_KEY"').strip()
    assert agent_keys.is_agent_key(made_up)
    server.ok("release a", HOSTED="true")
    assert "made-up key" in server.text("calls")
    server.put("unreadable", "mayinsa:b")
    assert "instead of 401" in server.refused("release b", HOSTED="true")
    assert server.live == "mayinsa:a"


def test_a_release_that_fails_only_behind_nginx_is_caught_before_the_switch(server):
    server.ok("release one")
    before = server.text("upstream.conf")
    server.put("proxied", "mayinsa:two")
    said = server.refused("release two")
    assert "visitors would not get an answer" in said
    assert server.live == "mayinsa:one" and server.text("upstream.conf") == before


def test_after_a_refused_release_the_live_one_gets_its_full_strength(server):
    server.ok("release one")
    server.ok("release two")
    server.put("broken", "mayinsa:three")
    server.refused("release three")  # before release one would have been stopped
    assert server.text("workers/app-green") == "1"
    server.ok("retire_old_slot")
    assert server.live == "mayinsa:two" and server.text("workers/app-green") == "2"


def test_a_release_the_site_cannot_be_reached_through_is_switched_back(server):
    server.ok("release one")
    server.put("unreachable", "mayinsa:two")
    said = server.refused("release two")
    assert "switched back" in said
    assert server.live == "mayinsa:one" and server.text("up/app-green") == ""
    assert server.history == ["mayinsa:one"]


def test_going_back_while_the_old_release_still_runs_starts_nothing(server):
    server.ok("release one")
    server.ok("release two")
    server.put("calls")
    server.ok("rollback_release")
    assert server.live == "mayinsa:one" and "start" not in server.text("calls")
    assert server.text("up/compactor") == "mayinsa:one"
    assert server.history == ["mayinsa:one"]
    assert "no earlier release" in server.refused("rollback_release")


def test_going_back_later_starts_the_old_release_first(server):
    server.ok("release one")
    server.ok("release two")
    server.put("now", "5000")
    server.ok("retire_old_slot")
    server.ok("rollback_release")
    assert server.live == "mayinsa:one"

    server.ok("release three")
    server.put("now", "9000")
    server.ok("retire_old_slot")
    server.put("broken", "mayinsa:one")
    assert "still live" in server.refused("rollback_release")
    assert server.live == "mayinsa:three"


def test_after_a_one_way_step_going_back_is_refused_and_says_why(server):
    server.ok("release one")
    server.ok("release two")
    server.put("steps", "applied          2027_01_01_drop  Drop the old column (one way)")
    server.put("now", "5000")
    server.ok("retire_old_slot")
    assert server.history == ["mayinsa:two"]
    said = server.refused("rollback_release")
    assert "removed what earlier releases need" in said and "Restore a backup" in said
    assert server.live == "mayinsa:two"


def test_an_ordinary_or_waiting_step_leaves_the_way_back_open(server):
    server.ok("release one")
    server.ok("release two")
    server.put("steps", "applied          2027_01_01_fill  Fill the new column",
               "waiting          2027_01_02_drop  Drop the old column (one way)")
    server.put("now", "5000")
    server.ok("retire_old_slot")
    server.ok("rollback_release")
    assert server.live == "mayinsa:one"


def test_without_our_nginx_the_app_is_replaced_and_put_back_when_it_fails(server):
    server.ok("release one", DOMAIN="localhost")
    server.put("broken", "mayinsa:two")
    server.refused("release two", DOMAIN="localhost")
    assert server.text("up/app") == "mayinsa:one"
    server.ok("release three", DOMAIN="localhost")
    assert server.text("up/app") == "mayinsa:three" and server.text("up/app-green") == ""
    assert server.text("workers/app") == "2"  # nothing runs beside it, so nothing would add one


def test_skipping_the_nginx_setup_still_switches_a_server_that_has_it(server):
    server.ok("release one")
    server.ok("release two", SKIP_EDGE="1")
    assert server.live == "mayinsa:two" and server.text("up/app") == "mayinsa:one"


def test_only_our_own_old_images_are_removed(server):
    for name in ("one", "two", "three", "four", "five"):
        server.ok(f"release {name}")
    server.put("images", *(f"mayinsa:{n}" for n in ("one", "two", "three", "four", "five")))
    server.put("calls")
    server.ok("load_slot_state; forget_old_images")
    assert server.text("calls").splitlines() == ["rmi mayinsa:one"]
    assert server.history == [f"mayinsa:{n}" for n in ("two", "three", "four", "five")]
