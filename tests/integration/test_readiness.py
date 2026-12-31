"""What a deploy asks a new release before it gets any traffic, and how it grows after."""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from mayinsa.config import get_settings


def _client(monkeypatch, **env: str) -> TestClient:
    for key, value in {"API_TOKEN": "t", "DOMAIN": "localhost", "REDIS_URL": "", **env}.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    from mayinsa.interfaces.http_api import create_app

    return TestClient(create_app())


@pytest.fixture(autouse=True)
def settings_afterwards(monkeypatch):
    yield
    monkeypatch.undo()
    get_settings.cache_clear()


def test_a_working_release_says_which_one_it_is(db, monkeypatch):
    answer = _client(monkeypatch, RELEASE="abc123").get("/ready")
    assert answer.status_code == 200
    assert answer.json() == {"status": "ok", "release": "abc123", "database": "ok",
                             "redis": "not used"}


def test_it_does_not_exist_for_anybody_coming_through_the_proxy(db, monkeypatch):
    client = _client(monkeypatch)
    for header in ("X-Forwarded-For", "CF-Connecting-IP"):
        assert client.get("/ready", headers={header: "203.0.113.7"}).status_code == 404
        assert client.get("/health", headers={header: "203.0.113.7"}).status_code == 200


def test_redis_away_is_said_and_does_not_hold_a_release_back(db, monkeypatch):
    answer = _client(monkeypatch, REDIS_URL="redis://127.0.0.1:1/0").get("/ready")
    assert answer.status_code == 200 and answer.json()["redis"] == "unavailable"


@pytest.mark.postgres_only  # a server's database is somewhere else and can be away
def test_a_database_that_is_away_is_not_ready_but_alive(db, monkeypatch):
    client = _client(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", "postgresql://nobody:x@127.0.0.1:1/none")
    get_settings.cache_clear()
    from mayinsa import db as database

    database.close_pool()
    answer = client.get("/ready")
    assert answer.status_code == 503
    assert answer.json()["database"] == "unavailable" and answer.json()["status"] == "unavailable"
    assert client.get("/health").status_code == 200


def test_a_release_ahead_of_its_database_is_not_ready(db, monkeypatch):
    from mayinsa.interfaces import readiness

    client = _client(monkeypatch)
    level, shipped = readiness.schema_levels()
    monkeypatch.setattr(readiness, "schema_levels", lambda: (level, shipped + 1))
    answer = client.get("/ready")
    assert answer.status_code == 503 and answer.json()["database"] == "migrations pending"


def _children(pid: int) -> int:
    return len(Path(f"/proc/{pid}/task/{pid}/children").read_text(encoding="ascii").split())


def _wait_for(what, seconds: float = 30) -> None:
    deadline = time.monotonic() + seconds
    while not what():
        assert time.monotonic() < deadline, "it did not happen in time"
        time.sleep(0.1)


@pytest.mark.posix_only  # the signal that asks for one more process
@pytest.mark.postgres_only
def test_a_server_started_small_takes_another_process_and_stops_when_told(db):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {**os.environ, "DATABASE_URL": get_settings().database_url, "DOMAIN": "localhost",
           "API_TOKEN": "t"}
    server = subprocess.Popen(
        [sys.executable, "-m", "mayinsa.interfaces.growing", "--host", "127.0.0.1", "--port",
         str(port), "--workers", "1", "--limit-concurrency", "64", "--forwarded-allow-ips",
         "127.0.0.1"], env=env)

    def answers() -> bool:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/ready", timeout=5) as answer:
                return answer.status == 200
        except OSError:
            return False

    try:
        _wait_for(answers)
        before = _children(server.pid)
        server.send_signal(signal.SIGTTIN)
        _wait_for(lambda: _children(server.pid) == before + 1)
        assert answers()
        server.send_signal(signal.SIGTERM)
        assert server.wait(timeout=30) in (0, -signal.SIGTERM)
    finally:
        if server.poll() is None:
            server.kill()
            server.wait()
