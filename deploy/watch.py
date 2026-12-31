"""Looks at the server once a minute and writes to the operator when something breaks.

Runs outside the app, with nothing but Python's own library, because an app that is down
cannot report itself. `deploy.sh --watch` starts it from cron and hands it the settings.
What it cannot see is the whole server being gone: WATCH_PING_URL is for that. It is called
only while all is well, so the service behind it notices silence.

One email when something turns bad, with what to do about it, and one when it is well again. A condition is GOOD only
on proof (an answer, a job's own mark); what could not be found out changes nothing.
"""

from __future__ import annotations

import json
import os
import shutil
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr
from pathlib import Path

GOOD, UNKNOWN = "good", "unknown"
SOON, LASTING = 1, 15  # minutes a condition must last; one, so a blink is no alarm
HOUR = 3600
WINDOW_MINUTES = 15
WELL_FOR, WELL_FOR_AGAIN = 3, 30  # minutes before it is called well; longer if it just was
WEEKLY, DAILY, OFTEN = 8 * 24, 26, 0.5  # hours: work done once a week, once a day, every five minutes
# (the job's mark, how old it may be, what it means when it is older)
JOBS = (
    ("done-backup", DAILY, "There is no fresh backup of the database"),
    ("done-base", DAILY, "There is no fresh copy of the database's files"),
    ("done-restore-test", DAILY, "No backup has been proven to restore lately"),
    ("done-log", OFTEN, "The database's log is no longer copied, so a restore would lose more"),
)
OUTSIDE = (
    ("done-outside", DAILY, "No backup has left this server lately"),
    ("done-outside-base", DAILY, "No copy of the database's files has left this server lately"),
    ("done-outside-settings", DAILY, "The settings have not left this server lately"),
    ("done-outside-log", OFTEN, "The database's log no longer leaves this server"),
    ("done-outside-proof", WEEKLY, "The copy outside has not been proven to restore lately"),
)
# What to do about each, for somebody who does not know the system by heart. A job or an
# inner fault that has no line of its own takes the one of its kind.
_BACK = "Did a new release go out just now? ./deploy.sh --rollback   Otherwise: ./deploy.sh"
ADVICE = {
    "site": _BACK, "app": _BACK, "database": _BACK,
    "redis": "./deploy.sh starts it again. Everything else keeps working meanwhile.",
    "disk": "Get a larger disk, or keep backups for fewer days (DB_BACKUP_RETENTION in .env). "
            "What fills it: du -xh / | sort -h | tail -20",
    "memory": "Restart the server (reboot); everything starts by itself. If it comes back, "
              "the server needs more memory.",
    "errors": "Did a new release go out just now? ./deploy.sh --rollback   What failed: "
              "./deploy.sh exec mayinsa faults",
    "slowness": "It often passes. What is slow: ./deploy.sh exec mayinsa timings",
    "here": "./deploy.sh --backup-db makes them now, and shows what stops it.",
    "outside": "./deploy.sh connect-backups tries the bucket, sends a copy, and shows what stops it.",
    "fault": "What it was and where: ./deploy.sh exec mayinsa faults",
}
# Said by the errors and slowness of requests already.
REACHED_SOMEBODY = {"request failed", "tool failed", "database unavailable"}

Finding = tuple[str, str]  # GOOD, UNKNOWN or what is wrong, and what it was seen by


def _get(url: str, seconds: float = 10) -> tuple[int, str]:
    """Status and body; 0 when there was no answer at all."""
    request = urllib.request.Request(url, headers={"User-Agent": "server-watch"})
    try:
        with urllib.request.urlopen(request, timeout=seconds) as answer:
            return answer.status, answer.read(200_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read(200_000).decode("utf-8", "replace")
    except (OSError, ValueError) as e:
        return 0, type(e).__name__


def _gb(size: float) -> str:
    return f"{size / 1024 ** 3:.1f} GB"


def _age(seconds: float) -> str:
    minutes = seconds / 60
    return f"{minutes:.0f} minutes" if minutes < 120 else f"{minutes / 60:.0f} hours"


class Watch:
    def __init__(self, env: dict[str, str], now: float | None = None) -> None:
        self.env = env
        self.now = time.time() if now is None else now
        self.state_dir = Path(env["STATE_DIR"])
        self.file = self.state_dir / "watch.json"
        self.state = self._load()
        self.status: dict = {}

    def _load(self) -> dict:
        fresh = {"since": self.now, "conditions": {}, "seen": {}, "minutes": [], "daily": "",
                 "well": {}, "address": ""}
        try:
            return {**fresh, **json.loads(self.file.read_text(encoding="utf-8"))}
        except FileNotFoundError:
            return fresh
        except ValueError:  # cut short by a full disk: begin again rather than never look
            return fresh

    def _save(self) -> None:
        beside = self.file.with_suffix(".new")
        beside.write_text(json.dumps(self.state), encoding="utf-8")
        os.replace(beside, self.file)

    # ---------------------------------------------------------------- what is looked at

    def site(self) -> Finding:
        url = self.env.get("WATCH_SITE", "")
        if not url:
            return UNKNOWN, "no public address"
        status, body = _get(url)
        if status == 200 and '"ok"' in body:
            return GOOD, url
        return f"{url} does not answer as it should ({status or body})", url

    def app(self) -> Finding:
        status, body = _get(f"http://127.0.0.1:{self.env['WATCH_PORT']}/status", 20)
        try:
            self.status = json.loads(body) if status in (200, 503) else {}
        except ValueError:
            self.status = {}
        if self.status:
            return GOOD, f"release {self.status.get('release')}"
        return f"The app does not answer on this server ({status or body})", ""

    def database(self) -> Finding:
        said = self.status.get("database")
        if said is None:
            return UNKNOWN, "the app did not say"
        return (GOOD if said == "ok" else f"The app cannot use the database ({said})"), said

    def redis(self) -> Finding:
        said = self.status.get("redis")
        if said in (None, "not used"):
            return UNKNOWN, said or "the app did not say"
        return (GOOD if said == "ok" else "Redis does not answer, so nobody is slowed down "
                "for asking too often"), said

    def disk(self) -> Finding:
        for path in ("/", self.env.get("BACKUP_DIR") or "/"):
            if not Path(path).exists():
                continue
            use = shutil.disk_usage(path)
            # more is asked for to be well again, or it would turn back and forth
            wanted = 0.20 if self._is_bad("disk") else 0.15
            if use.free < wanted * use.total:
                return f"Only {_gb(use.free)} of {_gb(use.total)} disk is free ({path})", path
        return GOOD, f"{_gb(shutil.disk_usage('/').free)} free"

    def memory(self) -> Finding:
        try:
            lines = Path("/proc/meminfo").read_text(encoding="ascii").splitlines()
        except OSError:
            return UNKNOWN, "no /proc/meminfo"
        kb = {name: int(rest.split()[0]) for name, rest in (line.split(":") for line in lines)}
        free = kb["MemAvailable"] + kb["SwapFree"]
        whole = kb["MemTotal"] + kb["SwapTotal"]
        wanted = 0.20 if self._is_bad("memory") else 0.10
        if free < wanted * whole:
            return f"Only {_gb(free * 1024)} of {_gb(whole * 1024)} memory and swap is free", ""
        return GOOD, f"{_gb(free * 1024)} free"

    def job(self, mark: str, may_be: float, means: str) -> Finding:
        try:
            done = float((self.state_dir / mark).read_text(encoding="ascii"))
        except FileNotFoundError:
            done = 0.0
        except ValueError:
            return UNKNOWN, f"{mark} cannot be read"
        old = self.now - (done or self.state["since"])  # a new server gets its first day
        if old < may_be * HOUR:
            return (GOOD if done else UNKNOWN), f"{_age(old)} ago"
        return f"{means} ({f'the last time was {_age(old)} ago' if done else 'it never was'})", ""

    def count_this_minute(self) -> None:
        """What the app counted since the last look, from numbers that only grow within an
        hour. The first look has nothing to compare with and counts nothing."""
        hours = self.status.get("hours")
        if hours is None:
            return
        flat = {f"{hour} {name}": n for hour, counts in hours.items()
                for name, n in (*((k, counts[k]) for k in ("calls", "failed", "slow")),
                                *((f"fault {f}", n) for f, n in counts["faults"].items()))}
        before = self.state["seen"]
        if before:
            grown: dict[str, int] = {}
            for key, n in flat.items():
                name = key.split(" ", 1)[1]
                grown[name] = grown.get(name, 0) + max(0, n - before.get(key, 0))
            self.state["minutes"].append([self.now, {k: n for k, n in grown.items() if n}])
        self.state["seen"] = flat
        self.state["minutes"] = [m for m in self.state["minutes"]
                                 if self.now - m[0] < WINDOW_MINUTES * 60]

    def _lately(self, name: str) -> int:
        return sum(grown.get(name, 0) for _, grown in self.state["minutes"])

    def errors(self) -> Finding:
        calls, failed = self._lately("calls"), self._lately("failed")
        seen = f"{failed} of {calls} requests failed in {WINDOW_MINUTES} minutes"
        if failed >= 5 and failed >= 0.02 * calls:
            return seen, ""
        return (GOOD if calls - failed >= 5 else UNKNOWN), seen

    def slowness(self) -> Finding:
        calls, slow = self._lately("calls"), self._lately("slow")
        seen = f"{slow} of {calls} requests took over a second in {WINDOW_MINUTES} minutes"
        if slow >= 5 and slow > 0.05 * calls:
            return seen, ""
        return (GOOD if calls - slow >= 5 else UNKNOWN), seen

    def fault(self, name: str) -> Finding:
        times = self._lately(f"fault {name}")
        if times >= 3:
            return f"{name[0].upper()}{name[1:]}, {times} times in {WINDOW_MINUTES} minutes", ""
        return (GOOD if not times and self._lately("calls") >= 5 else UNKNOWN), f"{times} times"

    # ------------------------------------------------------------------ what is made of it

    def look(self) -> dict[str, tuple[int, Finding]]:
        app = self.app()  # first: the others read what it said
        self.count_this_minute()
        found: dict[str, tuple[int, Finding]] = {
            "site": (SOON, self.site()), "app": (SOON, app), "database": (SOON, self.database()),
            "redis": (LASTING, self.redis()), "disk": (LASTING, self.disk()),
            "memory": (LASTING, self.memory()), "errors": (SOON, self.errors()),
            "slowness": (LASTING, self.slowness())}
        if self.env.get("WATCH_BACKUPS") == "1":
            for mark, may_be, means in JOBS + (OUTSIDE if self.env.get("CLOUDFLARE_BACKUP_BUCKET") else ()):
                found[mark.removeprefix("done-")] = (SOON, self.job(mark, may_be, means))
        told = {n[6:] for n in self.state["conditions"] if n.startswith("fault ")}
        happened = {n[6:] for _, grown in self.state["minutes"] for n in grown
                    if n.startswith("fault ")}
        for name in sorted((told | happened) - REACHED_SOMEBODY):
            found[f"fault {name}"] = (SOON, self.fault(name))
        return found

    def _is_bad(self, name: str) -> bool:
        return self.state["conditions"].get(name, {}).get("told", False)

    def _stays_well(self, name: str) -> bool:
        """What breaks and mends every other minute is broken, and one mail says so."""
        entry = self.state["conditions"][name]
        good_since = entry.setdefault("good since", self.now)
        lately = entry["since"] - self.state["well"].get(name, 0) < HOUR
        return self.now - good_since >= ((WELL_FOR_AGAIN if lately else WELL_FOR) - 0.5) * 60

    def decide(self, found: dict[str, tuple[int, Finding]]) -> tuple[list[str], list[str]]:
        """What to write about: newly bad, and well again. ``_told`` marks them as said."""
        conditions, bad, well = self.state["conditions"], [], []
        for name, (minutes, (verdict, _)) in found.items():
            if verdict == UNKNOWN:
                continue
            if verdict == GOOD:
                if not self._is_bad(name):
                    conditions.pop(name, None)
                elif self._stays_well(name):
                    well.append(name)
                continue
            entry = conditions.setdefault(name, {"since": self.now, "told": False})
            entry["what"] = verdict
            entry.pop("good since", None)
            if not entry["told"] and self.now - entry["since"] >= (minutes - 0.5) * 60:
                bad.append(name)
        return bad, well

    def _message(self, bad: list[str], well: list[str]) -> tuple[str, str]:
        conditions, lines = self.state["conditions"], []
        still = [n for n in conditions if conditions[n]["told"] and n not in well]
        for heading, names in (("Wrong", bad), ("Fixed", well), ("Still wrong", still)):
            if names:
                lines.append(f"{heading}:")
                for n in names:
                    lines.append(f"- {conditions[n]['what']}" + self._when(n))
                    lines += [f"  What to do: {self._advice(n)}"] if names is not well else []
                lines.append("")
        first = conditions[(bad or well)[0]]["what"]
        more = len(bad or well) - 1
        subject = f"{'' if bad else 'Fixed: '}{first}{f' (and {more} more)' if more else ''}"
        return subject, "\n".join(lines + ["Sign in to the server first, then look at everything:",
                                           *self._sign_in()])

    def _sign_in(self) -> list[str]:
        address = self.env.get("WATCH_ADDRESS")
        return [*([f"  ssh root@{address}"] if address else []),
                f"  {self.env.get('WATCH_HELP', './deploy.sh --watch')}"]

    @staticmethod
    def _advice(name: str) -> str:
        kind = name.split(" ")[0].split("-")[0]
        return ADVICE.get(kind) or ADVICE["here"]

    def hello(self) -> tuple[str, str] | None:
        """A new address is written to at once: one that is misspelt shows the same day."""
        address = self.env.get("WATCH_EMAIL", "")
        if not address or self.state["address"] == address:
            return None
        return ("Messages from this server come here", "\n".join([
            "One mail when something breaks, one when it is fixed, and one a day that says all "
            "is well.", "", "To look yourself:", *self._sign_in()]))

    def _when(self, name: str) -> str:
        return f" (for {_age(self.now - self.state['conditions'][name]['since'])})"

    def daily(self, found: dict[str, tuple[int, Finding]]) -> tuple[str, str] | None:
        """Once a day, all well or not: from then on silence means something is wrong."""
        clock = time.gmtime(self.now)
        today = time.strftime("%Y-%m-%d", clock)
        if self.state["daily"] == today or clock.tm_hour < int(self.env.get("WATCH_DAILY_HOUR") or 7):
            return None
        wrong = [c["what"] for c in self.state["conditions"].values() if c["told"]]
        lines = [f"- {what}" for what in wrong] or ["Everything that is watched is well."]
        lines += ["", *(f"{name}: {seen}" for name, (_, (verdict, seen)) in found.items()
                        if verdict == GOOD and seen)]
        unknown = [f"{name}: {seen}" for name, (_, (verdict, seen)) in found.items() if verdict == UNKNOWN]
        lines += ["", "Nothing to go by yet:", *unknown] if unknown else []
        return (f"{len(wrong)} wrong" if wrong else "All well"), "\n".join(lines)

    def run(self, send: Callable[[str, str], None], ping: Callable[[], None]) -> dict:
        found = self.look()
        bad, well = self.decide(found)
        try:
            hello = self.hello()
            if hello:
                send(*hello)
                self.state["address"] = self.env["WATCH_EMAIL"]
            if bad or well:
                send(*self._message(bad, well))
                for name in bad:
                    self.state["conditions"][name]["told"] = True
                for name in well:
                    del self.state["conditions"][name]
                    self.state["well"][name] = self.now
            note = self.daily(found)
            if note:
                send(*note)
                self.state["daily"] = time.strftime("%Y-%m-%d", time.gmtime(self.now))
            if not any(c["told"] for c in self.state["conditions"].values()):
                ping()
        finally:  # what could not be sent is not marked as said, and is tried in a minute
            self._save()
        return found


def mail(env: dict[str, str], subject: str, body: str) -> None:
    to, host = env.get("WATCH_EMAIL", ""), env.get("SMTP_HOST", "")
    if not (to and host):
        return
    message = EmailMessage()
    sender = env.get("SMTP_FROM") or f"Mayinsa <no-reply@{env.get('DOMAIN') or 'localhost'}>"  # as the app has it
    message["From"], message["To"] = sender, to
    message["Subject"] = f"{env.get('SITE_NAME', 'server')}: {subject}"[:200]
    message["Date"] = formatdate()
    message["Message-ID"] = make_msgid(domain=parseaddr(sender)[1].split("@")[-1] or None)
    message.set_content(body)
    port, safe = int(env.get("SMTP_PORT") or 587), ssl.create_default_context()
    direct = port in (465, 2465)
    with (smtplib.SMTP_SSL(host, port, timeout=20, context=safe) if direct
          else smtplib.SMTP(host, port, timeout=20)) as line:
        if not direct:
            line.starttls(context=safe)
        if env.get("SMTP_USER"):
            line.login(env["SMTP_USER"], env.get("SMTP_PASSWORD", ""))
        line.send_message(message)


def main() -> int:
    env = dict(os.environ)
    watch = Watch(env)

    def send(subject: str, body: str) -> None:
        print(f"SAID {subject}")
        mail(env, subject, body)

    def ping() -> None:
        url = env.get("WATCH_PING_URL")
        if url:
            status, said = _get(url)
            if status != 200:
                print(f"the outside check could not be reached ({status or said})", file=sys.stderr)

    try:
        found = watch.run(send, ping)
    except (OSError, smtplib.SMTPException) as e:
        print(f"could not write to the operator: {type(e).__name__}", file=sys.stderr)
        return 1
    for name, (_, (verdict, seen)) in found.items():
        print(f"{name}: {verdict}" + (f" ({seen})" if seen else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
