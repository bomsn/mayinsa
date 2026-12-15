"""What a SQLite store serves, and how it refuses what it doesn't.

The memory service (MCP, /v1, the CLI) runs the same on either store; the server
features keep their state in Postgres. On a SQLite file they are absent, never broken:
no dashboard or OAuth routes, no tokens but the static one, and anything that would
reach Postgres directly (accounts, embeddings) says why it can't, in words.
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.sqlite_only

_TOKEN = "sqlite-server-secret"
_H = {"Authorization": f"Bearer {_TOKEN}"}


@pytest.fixture()
def client(db, monkeypatch):
    from starlette.testclient import TestClient

    from mayinsa.config import get_settings

    monkeypatch.setenv("API_TOKEN", _TOKEN)
    monkeypatch.setenv("DOMAIN", "localhost")
    get_settings.cache_clear()
    from mayinsa.interfaces.http_api import create_app

    with TestClient(create_app()) as c:
        yield c
    monkeypatch.undo()
    get_settings.cache_clear()


def test_the_memory_service_is_served_and_the_server_features_are_absent(client, project):
    assert client.get("/health").json() == {"status": "ok"}
    r = client.post("/v1/remember", headers=_H, json={
        "project": project, "type": "idea", "content": "Serve the local store over stdio."})
    assert r.status_code == 200 and r.json()["item"] == "#1"
    assert client.post("/v1/list", headers=_H, json={"project": project}).status_code == 200
    for path in ("/", "/app", "/login", "/app/api/bootstrap", "/app/api/agent-keys",
                 "/app/api/board", "/app/api/handoffs",
                 "/.well-known/oauth-authorization-server", "/authorize", "/register"):
        assert client.get(path).status_code == 404, path


def test_only_the_static_token_opens_the_door(client):
    from mayinsa import names
    from mayinsa.interfaces import oauth

    import time

    import jwt

    # a token signed with the server's own key, which verifies: valid on Postgres, but
    # nothing here issues tokens (minting needs the client registry), so nothing may
    # accept one
    now = int(time.time())
    signed = jwt.encode({"iss": oauth._issuer(), "aud": oauth._resource(), "sub": "user-1",
                         "client_id": "a-client", "client_name": "A client",
                         "scope": oauth._SCOPE, "iat": now, "exp": now + 600},
                        oauth._jwt_key(), algorithm="HS256")
    assert oauth.verify_jwt(signed) is not None
    fake_agent_key = f"{names.APP}_ak_" + "A" * 43
    for bad in ("", "Bearer nope", f"Bearer {signed}", f"Bearer {fake_agent_key}"):
        r = client.post("/v1/context", headers={"Authorization": bad}, json={"project": "global"})
        assert r.status_code == 401, bad
        assert r.headers["www-authenticate"] == "Bearer"  # no OAuth discovery to point at
    assert client.post("/v1/context", headers=_H, json={"project": "global"}).status_code == 200


def test_accounts_and_embeddings_say_they_need_postgres(db, monkeypatch):
    from typer.testing import CliRunner

    from mayinsa.config import get_settings
    from mayinsa.core import accounts, agent_keys, service
    from mayinsa.core.errors import ServerOnly
    from mayinsa.interfaces.cli import app

    with pytest.raises(ServerOnly, match="Postgres feature"):
        accounts.list_users()
    with pytest.raises(ServerOnly, match="Postgres feature"):
        agent_keys.list_keys()
    out = CliRunner().invoke(app, ["user", "add", "a@example.com", "correct horse battery"])
    assert out.exit_code == 1 and "ServerOnly" in out.output and "SQLite file" in out.output

    monkeypatch.setenv("EMBEDDINGS", "on")
    get_settings.cache_clear()
    try:
        with pytest.raises(ServerOnly, match="pgvector"):
            service.list_projects()
    finally:
        monkeypatch.setenv("EMBEDDINGS", "off")
        get_settings.cache_clear()
