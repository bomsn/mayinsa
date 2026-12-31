"""A person's browser at the server's own pages: signing in, being in, signing out."""

from __future__ import annotations

import re

from httpx import Response
from starlette.testclient import TestClient

_SECRET = re.compile(r'name="csrf" value="([^"]+)"')


def form_secret(page: Response) -> str:
    """What a form of the page sends back, which only this browser was given."""
    return _SECRET.search(page.text).group(1)


def sign_in(client: TestClient, email: str, password: str, **headers: str) -> Response:
    return client.post("/login", headers=headers, follow_redirects=False, data={
        "email": email, "password": password, "mode": "login",
        "csrf": form_secret(client.get("/login"))})


def inside(client: TestClient) -> bool:
    """Whether the browser is signed in: a stranger is sent to the sign-in page."""
    return client.get("/app", follow_redirects=False).status_code == 200


def sign_out(client: TestClient) -> Response:
    return client.post("/sign-out", data={"csrf": form_secret(client.get("/app"))},
                       follow_redirects=False)
