"""Every route of the running server is asked for without signing in, and must refuse.

The list of routes comes from the app itself, so a new one is covered the day it is added:
it refuses a stranger, or its author adds it to PUBLIC and says there why anybody may call
it. Reading is held to the same rule as writing.
"""

from __future__ import annotations

import anyio
import pytest
from fastapi.routing import iter_route_contexts
from starlette.routing import Route
from starlette.testclient import TestClient

from mayinsa import config

pytestmark = pytest.mark.postgres_only

# What anybody may call, and why. Everything else must answer 401 or 403.
PUBLIC = {
    ("GET", "/"): "sends a stranger to the sign-in page",
    ("GET", "/connect"): "the link an app that lost its connection hands to its person: it only leads "
                         "to the sign-in page or their own page",
    ("GET", "/app"): "sends a stranger to the sign-in page",
    ("GET", "/health"): "says only that the process is alive",
    ("GET", "/ready"): "answers on the server itself; through the proxy it does not exist",
    ("GET", "/status"): "as /ready; numbers for the whole server and nobody's name",
    ("GET", "/docs"): "the API's shape, which is in the public source",
    ("GET", "/docs/oauth2-redirect"): "part of the page above",
    ("GET", "/redoc"): "the same shape, laid out differently",
    ("GET", "/openapi.json"): "the same shape, for programs",
    ("GET", "/assets/{path}"): "styles and scripts of the sign-in page",
    ("GET", "/login"): "signing in",
    ("POST", "/login"): "signing in",
    ("POST", "/sign-out"): "without the secret of its own form it changes nothing",
    ("GET", "/signup"): "signing up",
    ("GET", "/verify-email"): "opened from an email",
    ("POST", "/verify-email"): "proves itself with the emailed secret",
    ("GET", "/resend-verification"): "before the first sign-in",
    ("POST", "/resend-verification"): "before the first sign-in",
    ("GET", "/forgot-password"): "cannot sign in, by definition",
    ("POST", "/forgot-password"): "cannot sign in, by definition",
    ("GET", "/reset-password"): "opened from an email",
    ("POST", "/reset-password"): "proves itself with the emailed secret",
    ("GET", "/.well-known/oauth-authorization-server"): "how an app finds the sign-in",
    ("GET", "/.well-known/oauth-protected-resource"): "how an app finds the sign-in",
    ("GET", "/.well-known/oauth-protected-resource/mcp"): "how an app finds the sign-in",
    ("POST", "/register"): "an app introduces itself before anybody signs in",
    ("GET", "/authorize"): "shows the sign-in and consent page",
    ("GET", "/oauth/continue"): "as /authorize, for the browser that began there",
    ("POST", "/oauth/login"): "signing in on that page",
    ("POST", "/oauth/signup"): "signing up on that page",
    ("POST", "/oauth/consent"): "proves itself with the pending request's secret",
    ("POST", "/token"): "proves itself with the one-time code",
}


def routes(app) -> set[tuple[str, str]]:
    """(method, path) of everything the app answers, mounted apps included. OPTIONS is left
    out: a browser asks it before a request, and it carries nothing."""
    found: set[tuple[str, str]] = set()
    for route in iter_route_contexts(app.routes):
        if isinstance(route.original_route, Route):
            found |= {(method, route.path) for method in route.methods}
        elif route.path.startswith("/assets"):
            found.add(("GET", f"{route.path}/{{path}}"))
        elif route.path == "/mcp":
            found |= {(method, "/mcp/") for method in ("GET", "POST", "DELETE")}
        else:
            raise AssertionError(f"{route.path}: a kind of route this test cannot ask for yet")
    return {(method, path) for method, path in found if method not in {"HEAD", "OPTIONS"}}


async def _status(app, method: str, path: str, token: str | None) -> int:
    """The status the app answers with. It hangs up right there: a stream that let a
    stranger in never ends, and waiting for it would hide the mistake in a stuck run."""
    headers = [(b"host", b"localhost"), (b"accept", b"application/json, text/event-stream")]
    if token:
        headers.append((b"authorization", f"Bearer {token}".encode()))
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
             "method": method, "scheme": "http", "path": path, "raw_path": path.encode(),
             "root_path": "", "query_string": b"", "headers": headers,
             "client": ("127.0.0.1", 50000), "server": ("localhost", 80), "state": {}}
    body = [{"type": "http.request", "body": b"", "more_body": False}]
    status = 0

    async def receive():
        if not body:
            await anyio.sleep_forever()
        return body.pop()

    with anyio.fail_after(20), anyio.CancelScope() as call:
        async def send(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                call.cancel()

        await app(scope, receive, send)
    assert status, f"{method} {path} did not answer"
    return status


def open_routes(app, client, token: str | None = None) -> set[tuple[str, str]]:
    """The routes that did anything but refuse a stranger."""
    answered = set()
    for method, path in sorted(routes(app)):
        status = client.portal.call(_status, app, method,
                                    path.replace("{", "").replace("}", ""), token)
        assert status != 429, "throttled: the answer says nothing about access"
        if status not in {401, 403}:
            answered.add((method, path))
    return answered


@pytest.fixture()
def app(db, monkeypatch):
    monkeypatch.setenv("API_TOKEN", "route-access-secret")
    monkeypatch.setenv("DOMAIN", "localhost")
    monkeypatch.setenv("OAUTH_ENABLED", "on")
    config.get_settings.cache_clear()
    from mayinsa.interfaces.http_api import create_app
    yield create_app()
    config.get_settings.cache_clear()


def _client(app):
    return TestClient(app, raise_server_exceptions=False)


def test_a_stranger_is_refused_everywhere_but_the_public_list(app):
    with _client(app) as client:
        unexpected = open_routes(app, client) - PUBLIC.keys()
    assert not unexpected, f"these answer without signing in: {sorted(unexpected)}"


def test_the_public_list_names_only_routes_that_exist(app):
    assert not PUBLIC.keys() - routes(app)


@pytest.mark.parametrize(("method", "path"), [
    ("DELETE", "/everything"), ("GET", "/login-as-anyone"), ("GET", "/app/api/new-report"),
])
def test_a_new_route_without_a_check_is_found(app, method, path):
    @app.api_route(path, methods=[method])
    def planted():
        return {"private": True}

    # Ahead of the mounts, where a real one would be.
    app.router.routes.insert(0, app.router.routes.pop())
    with _client(app) as client:
        assert (method, path) in open_routes(app, client) - PUBLIC.keys()


def test_a_wrong_token_is_refused_like_none(app):
    with _client(app) as client:
        assert open_routes(app, client, token="wrong") <= PUBLIC.keys()


def test_the_right_token_is_let_in(app):
    """The other tests would also pass on a server that refuses everybody."""
    with _client(app) as client:
        assert ("GET", "/v1/projects") in open_routes(app, client, token="route-access-secret")
