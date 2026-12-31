"""The look at the server every minute: each thing it watches is broken here, must be written
about once, and once more when it is well again."""

from __future__ import annotations

import importlib.util
import json
import threading
from collections import namedtuple
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from mayinsa.config import load_settings

_SPEC = importlib.util.spec_from_file_location(
    "server_watch", Path(__file__).resolve().parents[2] / "deploy" / "watch.py")
watch = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(watch)

START = 1_797_984_000.0  # midnight UTC, so the daily line is hours away
Disk = namedtuple("Disk", "total used free")
GB = 1024 ** 3
DAILY = {"done-backup", "done-base", "done-restore-test", "done-outside", "done-outside-base",
         "done-outside-settings"}
OFTEN = {"done-log", "done-outside-log"}


class Server:
    """An app whose /status and /health say what the test wants, and its operator."""

    def __init__(self, folder: Path, monkeypatch) -> None:
        self.now, self.mails, self.pings, self.mail_works = START, [], 0, True
        self.up, self.health, self.disk_free, self.free_memory = True, 200, 50, 900
        self.said = {"status": "ok", "release": "abc", "database": "ok", "redis": "ok",
                     "hours": {"H": {"calls": 0, "failed": 0, "slow": 0, "faults": {}}}}
        self.folder = folder
        self.log_jobs = set(OFTEN)  # they do their work every few minutes
        self.jobs_done(DAILY)
        server = self

        class Door(BaseHTTPRequestHandler):
            def do_GET(self):
                body, code = ((server.said, 200 if server.said["database"] == "ok" else 503)
                              if self.path == "/status" else ({"status": "ok"}, server.health))
                self.send_response(code if server.up or self.path != "/status" else 502)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def log_message(self, *args):
                pass

        self.http = HTTPServer(("127.0.0.1", 0), Door)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        port = self.http.server_address[1]
        self.env = {"STATE_DIR": str(folder), "WATCH_PORT": str(port), "WATCH_BACKUPS": "1",
                    "WATCH_SITE": f"http://127.0.0.1:{port}/health", "CLOUDFLARE_BACKUP_BUCKET": "x"}
        monkeypatch.setattr(watch.shutil, "disk_usage", lambda path: Disk(
            100 * GB, (100 - self.disk_free) * GB, self.disk_free * GB))
        read = Path.read_text
        monkeypatch.setattr(Path, "read_text", lambda path, *a, **k: (
            f"MemTotal: 1000 kB\nMemAvailable: {self.free_memory} kB\nSwapTotal: 0 kB\n"
            "SwapFree: 0 kB\n" if path.name == "meminfo" else read(path, *a, **k)))

    def jobs_done(self, marks: set[str]) -> None:
        for mark in marks:
            (self.folder / mark).write_text(str(self.now), encoding="ascii")

    def asked(self, calls: int, failed: int = 0, slow: int = 0, **faults: int) -> None:
        hour = self.said["hours"]["H"]
        for name, n in (("calls", calls), ("failed", failed), ("slow", slow)):
            hour[name] += n
        for name, n in faults.items():
            name = name.replace("_", " ")
            hour["faults"][name] = hour["faults"].get(name, 0) + n

    def minutes(self, n: int = 1, each=lambda: None) -> list[str]:
        """The next minutes, and the subjects written in them."""
        before = len(self.mails)
        for _ in range(n):
            each()
            self.now += 60
            self.jobs_done(self.log_jobs)

            def send(subject, body):
                if not self.mail_works:
                    raise OSError("no mail")
                self.mails.append((subject, body))

            def ping():
                self.pings += 1

            try:
                watch.Watch(self.env, self.now).run(send, ping)
            except OSError:
                pass
        return [subject for subject, _ in self.mails[before:]]


@pytest.fixture()
def server(tmp_path, monkeypatch):
    it = Server(tmp_path, monkeypatch)
    assert it.minutes(3) == [] and it.pings == 3  # all is well, and only the outside hears it
    yield it
    it.http.shutdown()
    it.http.server_close()


def _set(name, value):
    return lambda server: setattr(server, name, value)


def _said(name, value):
    return lambda server: server.said.update({name: value})


@pytest.mark.parametrize("broken, mended, words, lasting", [
    (_set("health", 500), _set("health", 200), "does not answer as it should (500)", False),
    (_set("up", False), _set("up", True), "does not answer on this server (502)", False),
    (_said("database", "unavailable"), _said("database", "ok"), "cannot use the database", False),
    (_said("redis", "unavailable"), _said("redis", "ok"), "Redis does not answer", True),
    (_set("disk_free", 14), _set("disk_free", 21), "Only 14.0 GB of 100.0 GB disk", True),
    (_set("free_memory", 90), _set("free_memory", 210), "memory and swap is free", True),
])
def test_each_is_said_once_when_it_breaks_and_once_when_it_is_well(
        server, broken, mended, words, lasting):
    broken(server)
    assert server.minutes(1) == []  # one minute may be a blink
    if lasting:
        assert server.minutes(13) == []
    (subject,) = server.minutes(60)
    assert words in subject and not subject.startswith("Fixed")
    pings = server.pings
    assert server.minutes(5) == [] and server.pings == pings  # the outside hears silence
    mended(server)
    (subject,) = server.minutes(30)
    assert subject.startswith("Fixed: ") and words in subject
    assert server.minutes(30) == [] and server.pings > pings


def test_a_disk_near_its_line_does_not_turn_back_and_forth(server):
    server.disk_free = 17
    assert server.minutes(30) == []
    server.disk_free = 14
    assert len(server.minutes(30)) == 1
    server.disk_free = 17  # above the line again, but not enough to call it well
    assert server.minutes(30) == []


@pytest.mark.parametrize("name, words", [
    ("done-backup", "no fresh backup"), ("done-base", "database's files"),
    ("done-restore-test", "proven to restore"), ("done-outside", "No backup has left"),
    ("done-outside-base", "copy of the database's files has left"),
    ("done-outside-settings", "settings have not left"),
])
def test_a_job_that_stopped_is_said_and_only_its_own_work_makes_it_well(server, name, words):
    server.now += 27 * 3600
    server.jobs_done(DAILY - {name})
    said = [s for s in server.minutes(3) if s != "All well" and "wrong" not in s]
    assert len(said) == 1 and words in said[0]
    server.now += 3600
    assert server.minutes(3) == []  # an hour more is no proof of anything
    server.jobs_done({name})
    assert [s.startswith("Fixed") for s in server.minutes(5)] == [True]


@pytest.mark.parametrize("name, words", [
    ("done-log", "log is no longer copied"), ("done-outside-log", "log no longer leaves"),
])
def test_a_log_that_stops_moving_is_said_within_the_hour(server, name, words):
    server.log_jobs.discard(name)
    assert server.minutes(28) == []
    (subject,) = server.minutes(10)
    assert words in subject
    server.log_jobs.add(name)
    (subject,) = server.minutes(10)
    assert subject.startswith("Fixed")


def test_what_breaks_and_mends_all_day_is_not_a_mail_each_time(server):
    def flap():
        server.health = 200 if round(server.now / 60) % 3 == 0 else 500

    assert len(server.minutes(60, flap)) == 1  # two minutes bad, one good
    server.health = 200
    assert len(server.minutes(5)) == 1

    def slower():
        server.health = 500 if round(server.now / 60) % 10 < 3 else 200

    said = [s.startswith("Fixed") for s in server.minutes(60, slower)]
    assert said == [False]  # it was well a moment ago, so now it has to last
    server.health = 200
    assert server.minutes(20) == []
    assert [s.startswith("Fixed") for s in server.minutes(15)] == [True]


def test_a_new_server_gets_a_day_before_its_backups_are_missed(server):
    (server.folder / "done-backup").unlink()
    assert server.minutes(10) == []
    server.now = START + 27 * 3600
    server.jobs_done(DAILY - {"done-backup"})
    assert any("it never was" in s for s in server.minutes(2))


def test_failing_requests_are_said_and_well_again_only_once_others_succeed(server):
    assert server.minutes(20, lambda: server.asked(100, failed=1)) == []  # 1 of 100 happens
    (subject,) = server.minutes(5, lambda: server.asked(20, failed=6))
    assert "requests failed in 15 minutes" in subject
    assert server.minutes(60) == []  # nobody asks, so nothing is proven
    (subject,) = server.minutes(20, lambda: server.asked(10))
    assert subject.startswith("Fixed: ")


def test_slow_answers_must_last_before_they_are_said(server):
    server.minutes(5, lambda: server.asked(20, slow=5))
    assert server.minutes(14, lambda: server.asked(500)) == []  # it passed
    server.minutes(16)
    (subject,) = server.minutes(20, lambda: server.asked(20, slow=5))
    assert "took over a second" in subject
    (subject,) = server.minutes(20, lambda: server.asked(20))
    assert subject.startswith("Fixed: ")


def test_hidden_failures_are_said_by_name_and_those_of_requests_not_twice(server):
    (subject,) = server.minutes(4, lambda: server.asked(20, email_not_sent=1, request_failed=1))
    assert subject == "Email not sent, 4 times in 15 minutes"
    assert server.minutes(16) == []
    (subject,) = server.minutes(5, lambda: server.asked(20))
    assert subject.startswith("Fixed: Email not sent")


def test_what_happened_before_the_first_look_is_no_news(tmp_path, monkeypatch):
    it = Server(tmp_path, monkeypatch)
    it.asked(100, failed=90)
    assert it.minutes(5) == []
    it.http.shutdown()
    it.http.server_close()


def test_a_mail_that_could_not_be_sent_is_sent_later_and_the_outside_hears_silence(server):
    server.health, server.mail_works, pings = 500, False, server.pings
    assert server.minutes(10) == []
    assert server.pings <= pings + 1  # the first minute may still have been a blink
    server.mail_works = True
    assert len(server.minutes(10)) == 1


def test_one_mail_holds_everything_of_a_minute_and_what_is_still_wrong(server):
    server.health = 500
    server.minutes(3)
    server.said["database"] = "unavailable"
    server.minutes(3)
    subject, body = server.mails[-1]
    assert "database" in subject
    assert "Wrong:\n- The app cannot use the database (unavailable) (for 1 minutes)\n  What to do: Did" in body
    assert "Still wrong:\n- http://" in body


def test_a_mail_says_what_to_do_and_how_to_get_there(server):
    server.env |= {"WATCH_ADDRESS": "192.0.2.7", "WATCH_HELP": "cd /srv && ./deploy.sh --watch"}
    (server.folder / "done-outside").write_text("1", encoding="ascii")
    server.minutes(3)
    _, body = server.mails[-1]
    assert "What to do: ./deploy.sh connect-backups" in body
    assert body.endswith("  ssh root@192.0.2.7\n  cd /srv && ./deploy.sh --watch")
    server.jobs_done({"done-outside"})
    server.minutes(5)
    assert "Fixed:" in server.mails[-1][1] and "What to do" not in server.mails[-1][1]


def test_everything_that_is_watched_has_something_to_do_about_it(server):
    server.asked(20, email_not_sent=1)
    server.minutes(1)
    looked = watch.Watch(server.env, server.now)
    server.asked(20, email_not_sent=1)
    for name in looked.look():
        advice = looked._advice(name)
        assert "outside" not in name or advice is watch.ADVICE["outside"]
        assert name.split(" ")[0].split("-")[0] in {*watch.ADVICE, "backup", "base", "restore", "log"}, name


def test_a_new_address_is_written_to_at_once_and_only_once(server):
    server.env["WATCH_EMAIL"] = "me@x.test"
    server.mail_works = False
    assert server.minutes(2) == []
    server.mail_works = True
    assert server.minutes(5) == ["Messages from this server come here"]
    server.env["WATCH_EMAIL"] = "other@x.test"
    assert server.minutes(5) == ["Messages from this server come here"]


def test_all_well_also_says_what_there_was_nothing_to_go_by_for(server):
    server.now = START + 7 * 3600
    server.jobs_done(DAILY)
    server.minutes(1)
    body = server.mails[-1][1]
    assert "Nothing to go by yet:" in body and "errors: 0 of 0 requests failed" in body


def test_once_a_day_it_says_that_all_is_well_or_what_is_not(server):
    server.now = START + 7 * 3600
    assert server.minutes(120) == ["All well"]
    server.now = START + 24 * 3600 + 8 * 3600 - 60
    server.jobs_done(DAILY)
    server.disk_free = 1
    assert server.minutes(1) == ["All well"]
    server.now += 24 * 3600
    server.jobs_done(DAILY)
    said = server.minutes(2)
    assert said[0].startswith("Only 1.0 GB") and said[1:] in ([], ["1 wrong"])


def test_a_state_file_cut_short_starts_again(server):
    (server.folder / "watch.json").write_text('{"since": 1', encoding="utf-8")
    assert server.minutes(2) == []
    assert json.loads((server.folder / "watch.json").read_text(encoding="utf-8"))["since"] > START


def test_the_mail_goes_out_encrypted_and_signed_in(monkeypatch):
    done, senders = [], []

    class Line:
        def __init__(self, host, port, timeout, **more):
            done.append((host, port, bool(more)))

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def starttls(self, context):
            done.append("locked")

        def login(self, user, password):
            done.append((user, password))

        def send_message(self, message):
            done.append((message["To"], message["Subject"]))
            senders.append(message["From"])

    monkeypatch.setattr(watch.smtplib, "SMTP", Line)
    monkeypatch.setattr(watch.smtplib, "SMTP_SSL", Line)
    env = {"WATCH_EMAIL": "me@x.test", "SMTP_HOST": "mail.test", "SMTP_USER": "u", "SITE_NAME": "mayinsa",
           "SMTP_PASSWORD": "p", "SMTP_FROM": "Mayinsa <info@x.test>"}
    watch.mail(env, "All well", "x")
    assert done == [("mail.test", 587, False), "locked", ("u", "p"), ("me@x.test", "mayinsa: All well")]
    done.clear()
    watch.mail({**env, "SMTP_PORT": "465"}, "All well", "x")
    assert done[0] == ("mail.test", 465, True) and "locked" not in done
    done.clear()
    watch.mail({"SMTP_HOST": "mail.test"}, "All well", "x")
    assert done == []
    watch.mail({**env, "SMTP_FROM": "", "DOMAIN": "memory.x.test"}, "All well", "x")
    monkeypatch.setenv("DOMAIN", "memory.x.test")
    monkeypatch.delenv("SMTP_FROM", raising=False)
    assert senders == ["Mayinsa <info@x.test>"] * 2 + [load_settings().smtp_from]
