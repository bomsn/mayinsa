"""What people, apps and the operator see when the database is away or refuses something:
an outage is said as one, a mistake of ours is counted, and nobody's text travels with it."""

from __future__ import annotations

import contextlib
import logging
import socket
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from starlette.testclient import TestClient

from mayinsa import config, logging_cfg, migrate, post_deploy
from mayinsa.core import accounts, agent_keys, faults, oauth_state, service, timings, workspaces
from mayinsa.db import CONNECT_SECONDS, close_pool, system_cursor, system_tx
from mayinsa.identity import acting_as
from mayinsa.interfaces import notices, oauth
from tests.accounts import TOKEN, own_server

pytestmark = pytest.mark.postgres_only

_SECRET = "wisteria"
_PASSWORD = "correct horse battery"
_MCP = {"Accept": "application/json, text/event-stream"}


@pytest.fixture(scope="module")
def _account(db):
    with own_server() as url:
        migrate.apply_migrations(include_optional=False)
        assert post_deploy.run()["ok"]
        user = accounts.create_user("alice@example.test", _PASSWORD, email_verified=True)
        with acting_as(workspaces.caller(user["id"], actor=f"user:{user['id']}")):
            service.create_project("shop")
            key = agent_keys.create_key("bot", default_project="shop", actor=user["email"])
        oauth_state.approve(user["id"], "an-app")
        yield url, {"agent key": key["key"], "token": TOKEN,
                    "connected app": oauth.mint_access_token("an-app", user["id"])[0],
                    "session": oauth.mint_session(user["id"])}


@pytest.fixture()
def server(_account, monkeypatch):
    url, credentials = _account
    monkeypatch.setenv("DATABASE_URL", url)
    close_pool()
    config.get_settings.cache_clear()
    with system_tx() as cur:
        cur.execute("DELETE FROM fg_faults")
        cur.execute("DELETE FROM fg_route_times")
    for tally in (faults.tally, timings.tally):
        tally._waiting.clear()
    faults._said.clear()
    yield credentials
    close_pool()
    config.get_settings.cache_clear()


def _app():
    from mayinsa.interfaces.http_api import create_app

    return create_app()


@pytest.fixture()
def database_goes_away(monkeypatch):
    """Call it, and the address of the database hangs up on everybody; with ``silent`` it
    takes the call and never says a word, which is the slower way to be away."""
    with socket.create_server(("127.0.0.1", 0)) as place:
        held = []

        def answer_the_phone(silent: bool) -> None:
            with contextlib.suppress(OSError):  # until the place is closed
                while True:
                    line, _ = place.accept()
                    held.append(line) if silent else line.close()

        def away(silent: bool = False) -> None:
            threading.Thread(target=answer_the_phone, args=(silent,), daemon=True).start()
            port = place.getsockname()[1]
            monkeypatch.setenv("DATABASE_URL", f"postgresql://nobody:x@127.0.0.1:{port}/none")
            config.get_settings.cache_clear()
            close_pool()

        yield away
        for line in held:
            line.close()


def _call(client, key: str, tool: str, **arguments):
    return client.post("/mcp/", headers={"Authorization": f"Bearer {key}", **_MCP}, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": tool, "arguments": arguments}})


# ------------------------------------------------------------------------- an outage


@pytest.mark.parametrize("who", ["agent key", "token", "connected app"])
def test_an_app_is_told_of_an_outage_and_never_that_it_is_signed_out(server, database_goes_away, who):
    app = _app()
    database_goes_away()
    with TestClient(app) as client:
        for answer in (client.get("/v1/projects", headers={"Authorization": f"Bearer {server[who]}"}),
                       _call(client, server[who], "list")):
            assert answer.status_code == 503, answer.text
            assert answer.headers["retry-after"] == "30"
            assert answer.json()["error"] == "temporarily_unavailable"
            assert "www-authenticate" not in answer.headers


@pytest.mark.parametrize("ask", [
    ("GET", "/app", None),
    ("POST", "/login", {"email": "alice@example.test", "password": _PASSWORD}),
    ("POST", "/forgot-password", {"email": "alice@example.test"}),
])
def test_a_person_is_told_of_an_outage_and_stays_signed_in(server, database_goes_away, ask):
    method, path, form = ask
    app = _app()
    with TestClient(app, follow_redirects=False) as client:
        if path != "/login":
            client.cookies.set(oauth._SESSION_COOKIE, server["session"])
        page = client.get(path, headers={"Accept": "text/html"}).text if form else ""
        if form:
            form |= {"csrf": page.split('name="csrf" value="')[1].split('"')[0]}
        database_goes_away()
        answer = client.request(method, path, data=form, headers={
            "Accept": "text/html", "Origin": "http://testserver"})
        assert answer.status_code == 503, answer.text[:300]
        assert "set-cookie" not in answer.headers and "location" not in answer.headers
        assert answer.headers["cache-control"] == "no-store"
        assert notices.UNAVAILABLE.heading in answer.text


def test_renewing_an_app_during_an_outage_never_ends_its_connection(server, database_goes_away):
    app = _app()
    database_goes_away()
    with TestClient(app) as client:
        answer = client.post("/token", data={"grant_type": "refresh_token", "refresh_token": "x",
                                             "client_id": "an-app"})
    assert answer.status_code == 503 and answer.json()["error"] == "temporarily_unavailable"


def test_a_tool_that_got_no_answer_in_time_says_so_and_not_that_memory_is_empty(
        server, _account, monkeypatch):
    monkeypatch.setenv("LOCK_TIMEOUT_MS", "200")
    config.get_settings.cache_clear()
    with (TestClient(_app()) as client, psycopg.connect(_account[0]) as other):
        other.execute("LOCK TABLE fg_types IN ACCESS EXCLUSIVE MODE")
        answer = _call(client, server["agent key"], "context", project="shop").json()["result"]
    assert answer["isError"]
    assert answer["content"][0]["text"].endswith(f"Unavailable: {notices.UNAVAILABLE.line}")
    assert [(r["fault"], r["route"]) for r in faults.recent(1)] == [
        ("database unavailable", "POST /mcp context")]
    (route,) = timings.slowest(1)
    assert (route["route"], route["calls"], route["failed"]) == ("POST /mcp context", 1, 1)


def test_a_silent_database_never_holds_anybody_past_the_web_servers_patience(
        server, database_goes_away):
    """More people at once than worker threads: one try is waited for, not one each."""
    app = _app()
    database_goes_away(silent=True)
    with TestClient(app) as client, ThreadPoolExecutor(40) as people:
        def ask(_):
            started = time.monotonic()
            status = client.get("/v1/projects", headers={"Authorization": f"Bearer {TOKEN}"})
            return status.status_code, time.monotonic() - started

        answers = list(people.map(ask, range(40)))
    assert {status for status, _ in answers} == {503}
    assert max(took for _, took in answers) < 3 * CONNECT_SECONDS


def test_counts_wait_for_the_database_and_are_written_once_it_is_back(
        server, _account, database_goes_away, monkeypatch):
    app = _app()
    database_goes_away()
    with TestClient(app) as client:
        client.get("/v1/projects", headers={"Authorization": f"Bearer {TOKEN}"})
    assert faults.tally.waiting()  # the server stopped, and could not write
    monkeypatch.setenv("DATABASE_URL", _account[0])
    config.get_settings.cache_clear()
    close_pool()
    faults.tally.write_out()
    timings.tally.write_out()
    assert {r["fault"]: r["times"] for r in faults.recent(1)} == {
        "check at the start failed": 1, "database unavailable": 1}
    assert timings.slowest(1)[0]["failed"] == 1


# -------------------------------------------------------------------- a mistake of ours


@pytest.fixture()
def refused_by_the_database(server):
    """The database refuses a row and repeats the whole of it in its error."""
    with system_tx() as cur:
        cur.execute(f"ALTER TABLE fg_memories ADD CONSTRAINT refused CHECK (content !~ '{_SECRET}')")
    yield server
    with system_tx() as cur:
        cur.execute("ALTER TABLE fg_memories DROP CONSTRAINT refused")


def test_what_was_being_saved_reaches_no_answer_no_log_and_no_count(
        refused_by_the_database, capfd):
    key = refused_by_the_database["agent key"]
    entry = {"type": "decision", "content": f"Orders of {_SECRET} ship on Mondays.",
             "metadata": {"topic": "orders"}}
    with TestClient(_app()) as client:  # the server's own logging, as it is in production
        tool = _call(client, key, "remember", project="shop", **entry)
        http = client.post("/v1/remember", json={"project": "shop", **entry},
                           headers={"Authorization": f"Bearer {key}"})
        batch = _call(client, key, "remember", project="shop", entries=[entry])
    assert tool.json()["result"]["isError"]
    assert f"ServerError: {notices.FAILED.line}" in tool.text
    assert http.status_code == 500 and http.json()["detail"] == notices.FAILED.line
    assert "not saved" in batch.text
    seen = faults.recent(1)
    assert {(r["fault"], r["error"], r["route"]) for r in seen} == {
        ("tool failed", "CheckViolation", "POST /mcp remember"),
        ("request failed", "CheckViolation", "POST /v1/remember"),
        ("one entry of a batch failed", "CheckViolation", "POST /mcp remember")}
    assert all(r["place"].startswith(("core/", "store/", "db.py")) for r in seen)
    out, err = capfd.readouterr()
    assert "tool failed: CheckViolation" in err
    for told in (tool.text, http.text, batch.text, str(seen), out, err):
        assert _SECRET not in told


def test_an_address_is_never_logged(server, capfd):
    with TestClient(_app()) as client:
        client.get(f"/v1/items?project={_SECRET}", headers={"Authorization": f"Bearer {TOKEN}"})
        client.get(f"/reset-password?token={_SECRET}")
        client.get(f"/{_SECRET}")
    err = capfd.readouterr().err
    assert "GET /reset-password -> " in err and "GET (no route) -> 404" in err
    assert _SECRET not in err
    assert logging.getLogger("uvicorn.access").disabled


# ----------------------------------------------------------------------------- timings


def test_a_servers_calls_are_timed_under_their_routes_with_their_queries(server):
    with TestClient(_app()) as client:
        for _ in range(3):
            assert not _call(client, server["agent key"], "context", project="shop").json()[
                "result"].get("isError")
        client.get("/v1/projects", headers={"Authorization": f"Bearer {server['agent key']}"})
        client.get("/v1/projects", headers={"Authorization": "Bearer wrong"})
    seen = {r["route"]: r for r in timings.slowest(1)}
    assert seen.keys() == {"POST /mcp context", "GET /v1/projects", "GET (no route)"}
    assert (seen["POST /mcp context"]["calls"], seen["POST /mcp context"]["failed"]) == (3, 0)
    assert seen["POST /mcp context"]["queries"] >= 5


def test_the_time_95_of_100_calls_stayed_within(server):
    hour = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    timings.tally.add((hour, "GET /a", 50), 95, 0, 3_000, 190)
    timings.tally.add((hour, "GET /a", 3_000), 5, 1, 10_000, 10)
    timings.tally.add((hour, "GET /b", 50), 94, 0, 3_000, 94)
    timings.tally.add((hour, "GET /b", 3_000), 6, 0, 12_000, 6)
    timings.tally.add((hour - timedelta(days=timings.KEEP_DAYS, hours=1), "GET /old", 50), 1, 0, 1, 1)
    timings.tally.write_out()
    assert timings.slowest(1) == [
        {"route": "GET /b", "calls": 100, "failed": 0, "within_ms": 3_000, "average_ms": 150,
         "queries": 1.0},
        {"route": "GET /a", "calls": 100, "failed": 1, "within_ms": 50, "average_ms": 130,
         "queries": 2.0}]
    assert timings.slowest(1, fewest_calls=101) == []
    with system_cursor() as cur:
        cur.execute("SELECT count(*) AS n FROM fg_route_times WHERE route = 'GET /old'")
        assert cur.fetchone()["n"] == 0  # nothing is kept longer than it is looked at


# ----------------------------------------------------------- what the watcher is told


def test_the_server_itself_hears_how_the_last_hours_went(server):
    with TestClient(_app()) as client:
        headers = {"Authorization": f"Bearer {server['agent key']}"}
        client.get("/v1/projects", headers=headers)
        for _ in range(3):  # its own looks are no proof that anybody was served
            client.get("/status")
        hour = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
        timings.tally.add((hour, "GET /slow", 3_000), 2, 1, 5_000, 2)
        timings.tally.add((hour, "GET /slow", timings.SLOW_MS), 4, 0, 3_600, 4)  # within a second
        faults.report(faults.Fault.MAIL, OSError("x"))
        for tally in (timings.tally, faults.tally):
            tally.write_out()
        answer = client.get("/status")
        for header in ("X-Forwarded-For", "CF-Connecting-IP"):
            assert client.get("/status", headers={header: "203.0.113.7"}).status_code == 404
    assert answer.status_code == 200
    said = answer.json()
    assert (said["database"], said["status"]) == ("ok", "ok")
    ((_, counts),) = said["hours"].items()
    assert counts == {"calls": 7, "failed": 1, "slow": 2, "faults": {"email not sent": 1}}


def test_an_unknown_past_is_not_said_to_be_a_good_one(server, database_goes_away):
    app = _app()
    database_goes_away()
    with TestClient(app) as client:
        answer = client.get("/status")
    assert answer.status_code == 503
    assert answer.json()["database"] == "unavailable" and answer.json()["hours"] is None


# ------------------------------------------------------------------ not ours to be woken for


def _counted() -> dict[str, tuple[int, int]]:
    timings.tally.write_out()
    with system_cursor() as cur:
        cur.execute("SELECT route, sum(calls)::int AS calls, sum(failed)::int AS failed "
                    "FROM fg_route_times GROUP BY route")
        return {r["route"]: (r["calls"], r["failed"]) for r in cur.fetchall()}


@pytest.mark.parametrize("headers", [
    {b"authorization": b"Bearer \xff\xfe"}, {b"authorization": "Bearer caf\u00e9".encode()},
    {b"authorization": b"\xff"}, {b"authorization": b"Bearer x", b"user-agent": b"\xff"},
])
def test_a_strangers_odd_letters_are_a_wrong_key_and_no_failure_of_ours(server, headers):
    with TestClient(_app()) as client:
        answer = client.get("/v1/projects", headers=list(headers.items()))
        assert answer.status_code == 401, answer.text
        assert [f for _, f in _counted().values()] == [0]


def test_a_stream_an_app_keeps_open_is_not_a_slow_answer(server):
    import anyio

    from mayinsa.interfaces.request_log import RequestLogMiddleware

    async def ask(method: str, kind: bytes) -> None:
        async def app(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": [(b"Content-Type", kind)]})
            await send({"type": "http.response.body", "body": b""})

        async def nothing(*_):
            return None

        await RequestLogMiddleware(app)({"type": "http", "method": method, "path": "/mcp/"}, nothing, nothing)

    anyio.run(ask, "GET", b"text/event-stream; charset=utf-8")
    assert _counted() == {}
    anyio.run(ask, "POST", b"text/event-stream")  # an answer to a call, however it is sent
    anyio.run(ask, "GET", b"application/json")
    assert _counted() == {"POST /mcp": (1, 0), "GET /mcp": (1, 0)}


def test_somebody_who_leaves_before_the_end_is_no_failure(server):
    import anyio

    app, sent = _app(), []

    async def ask() -> None:
        async def left():
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        await app({"type": "http", "method": "POST", "path": "/register", "raw_path": b"/register",
                   "query_string": b"", "headers": [], "client": ("127.0.0.1", 1), "scheme": "http",
                   "server": ("localhost", 80), "root_path": "", "http_version": "1.1"}, left, send)

    anyio.run(ask)
    faults.tally.write_out()
    assert faults.recent(1) == []


def test_an_outage_in_the_middle_of_several_saves_says_which_ones_are_safe(server, database_goes_away):
    class CutAfterOne(list):
        def __iter__(self):
            for n, entry in enumerate(super().__iter__()):
                if n == 1:
                    database_goes_away()
                yield entry

    entries = [{"type": "task", "content": f"{word} the shelves"} for word in ("Paint", "Move", "Sell")]
    with acting_as(agent_keys.authenticate(server["agent key"])):
        first, second, third = service.remember_many("shop", CutAfterOne(entries))
        assert first.status == "stored"
        for lost in (second, third):
            assert lost.status == "rejected" and "save this entry again in a minute" in lost.reason
        with pytest.raises(psycopg.OperationalError):  # nothing saved: the outage itself
            service.remember_many("shop", entries)


def test_the_first_request_after_the_database_restarted_is_answered(server):
    """Each thread keeps its connection, and a restart ends them all while nobody asks."""
    with system_cursor() as cur:
        cur.execute("SELECT pg_backend_pid() AS pid")
        mine = cur.fetchone()["pid"]
    with psycopg.connect(config.get_settings().database_url, autocommit=True) as other:
        other.execute("SELECT pg_terminate_backend(%s)", (mine,))
        while other.execute("SELECT 1 FROM pg_stat_activity WHERE pid = %s", (mine,)).fetchone():
            time.sleep(0.01)
    with system_cursor() as cur:
        cur.execute("SELECT 1 AS one")
        assert cur.fetchone()["one"] == 1


def _step(name: str, forward):
    step = types.ModuleType(name)
    step.ID, step.TITLE, step.DIALECTS = name, "a step", ("postgres",)
    step.precondition, step.verify, step.forward = (lambda ctx: None), (lambda ctx: None), forward
    return step


def test_a_failed_data_step_is_recorded_without_the_row_it_failed_on(server, capfd):
    def refused(ctx):
        ctx.execute(f"INSERT INTO fg_projects (slug, title) VALUES (NULL, '{_SECRET}')")

    def our_own_words(ctx):
        raise ValueError("3 rows are left")

    logging_cfg.configure_logging()
    report = post_deploy.run(modules=[_step("9_refused", refused)])
    (row,) = report["results"]
    assert row["status"] == "failed"
    assert row["detail"] == "NotNullViolation (23502 fg_projects)"  # enough to look for it
    (row,) = post_deploy.run(modules=[_step("9_words", our_own_words)])["results"]
    assert row["detail"] == "ValueError: 3 rows are left"
    logs = "".join(capfd.readouterr())
    assert "NotNullViolation (23502 fg_projects)" in logs and _SECRET not in logs


def test_a_failed_schema_change_is_said_without_the_row_it_failed_on(server, monkeypatch, capsys):
    def refused(**_):
        with system_tx() as cur:
            cur.execute("INSERT INTO fg_projects (slug, title) VALUES (NULL, %s)", (_SECRET,))

    monkeypatch.setattr(migrate, "apply_migrations", refused)
    assert migrate.main([]) == 1
    said = "".join(capsys.readouterr())
    assert "a schema migration failed: NotNullViolation (23502 fg_projects)" in said
    assert _SECRET not in said
