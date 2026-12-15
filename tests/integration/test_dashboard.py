"""Browser privacy, real memory editing, and durable connector renewal."""

import hashlib
import os
import re
import subprocess
import sys
import uuid

import pytest
from starlette.testclient import TestClient

from mayinsa import config
from mayinsa.core import accounts, render, service
from mayinsa.db import fetch_all, tx
from tests.integration.provenance import saved_on

pytestmark = pytest.mark.postgres_only  # the dashboard is a server feature, Postgres only


@pytest.fixture
def browser_client(db, monkeypatch):
    monkeypatch.setenv("DOMAIN", "localhost")
    monkeypatch.setenv("API_TOKEN", "dashboard-test-token")
    monkeypatch.setenv("JWT_SECRET", "dashboard-test-signing-key")
    config.get_settings.cache_clear()
    email = f"dashboard-{uuid.uuid4().hex}@example.com"
    user = accounts.create_user(email, "correct horse battery", name="Reader")
    from mayinsa.interfaces.http_api import create_app
    with TestClient(create_app()) as client:
        yield client, user
    with tx() as cur:
        cur.execute("DELETE FROM fg_users WHERE id=%s", (user["id"],))
    config.get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _own_fixture_project(request):
    if "browser_client" in request.fixturenames and "project" in request.fixturenames:
        _, user = request.getfixturevalue("browser_client")
        slug = request.getfixturevalue("project")
        with tx() as cur:
            cur.execute("UPDATE fg_projects SET owner_user_id = %s WHERE slug = %s",
                        (user["id"], slug))


def sign_in(client, user):
    page = client.get("/login")
    nonce = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    response = client.post("/login", data={"email": user["email"], "password": "correct horse battery",
                                         "csrf": nonce}, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/app"
    return {"X-CSRF-Token": client.get("/app/api/bootstrap").json()["csrf"]}


def test_sign_in_and_saves_through_the_tls_proxy(db, monkeypatch):
    """Production: the browser is on https://<DOMAIN> while the app behind nginx is
    reached at another URL (uvicorn doesn't trust the forwarded scheme across the Docker
    bridge), so comparing Origin with the request's own URL refused every sign-in with
    403 "This request must come from <the product>." Pages from anywhere else still are."""
    monkeypatch.setenv("DOMAIN", "memory.example.com")
    monkeypatch.setenv("API_TOKEN", "dashboard-proxy-test-token-0123456789")
    monkeypatch.setenv("JWT_SECRET", "dashboard-proxy-test-signing-key-0123456789")
    config.get_settings.cache_clear()
    user = accounts.create_user(f"proxy-{uuid.uuid4().hex}@example.com",
                                "correct horse battery", name="Proxy")
    ours = {"Origin": "https://memory.example.com"}
    from mayinsa.interfaces.http_api import create_app
    try:
        with TestClient(create_app(), base_url="https://app-behind-nginx:8080") as client:
            def post_login(origin):
                page = client.get("/login")
                nonce = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
                return client.post("/login", headers={"Origin": origin}, follow_redirects=False,
                                   data={"email": user["email"], "password": "correct horse battery",
                                         "csrf": nonce})
            for foreign in ("https://evil.example", "http://memory.example.com"):
                refused = post_login(foreign)
                assert refused.status_code == 403, foreign
                assert refused.json()["detail"] == "This request must come from this site's own pages."
            signed_in = post_login(ours["Origin"])
            assert signed_in.status_code == 303 and signed_in.headers["location"] == "/app"
            csrf = client.get("/app/api/bootstrap").json()["csrf"]
            assert client.post("/app/api/logout", headers={**ours, "X-CSRF-Token": csrf}
                               ).status_code == 200
        # Real nginx forwards Host: <DOMAIN> over plain http on loopback; http://<DOMAIN>
        # must still be refused (403) when the public issuer is https://<DOMAIN>.
        with TestClient(create_app(), base_url="http://memory.example.com") as http_client:
            page = http_client.get("/login")
            nonce = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
            cookie = page.headers["set-cookie"].split(";", 1)[0]
            refused_http = http_client.post(
                "/login",
                headers={"Origin": "http://memory.example.com", "Cookie": cookie},
                follow_redirects=False,
                data={"email": user["email"], "password": "correct horse battery", "csrf": nonce},
            )
            assert refused_http.status_code == 403
            accepted_https = http_client.post(
                "/login",
                headers={"Origin": "https://memory.example.com", "Cookie": cookie},
                follow_redirects=False,
                data={"email": user["email"], "password": "correct horse battery", "csrf": nonce},
            )
            assert accepted_https.status_code == 303 and accepted_https.headers["location"] == "/app"
        # Mixed-case / trailing-slash DOMAIN still normalizes to lowercase issuer,
        # and closed signup hides the login-switch link from layout and accessibility tree.
        monkeypatch.setenv("DOMAIN", "Memory.Example.COM/")
        monkeypatch.setenv("OPEN_SIGNUP", "false")
        config.get_settings.cache_clear()
        with TestClient(create_app(), base_url="http://memory.example.com") as norm_client:
            page = norm_client.get("/login")
            assert 'class="login-switch"' not in page.text
            nonce = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
            cookie = page.headers["set-cookie"].split(";", 1)[0]
            ok = norm_client.post(
                "/login",
                headers={"Origin": "https://memory.example.com", "Cookie": cookie},
                follow_redirects=False,
                data={"email": user["email"], "password": "correct horse battery", "csrf": nonce},
            )
            assert ok.status_code == 303 and ok.headers["location"] == "/app"
    finally:
        with tx() as cur:
            cur.execute("DELETE FROM fg_users WHERE id=%s", (user["id"],))
        config.get_settings.cache_clear()


def test_dashboard_login_and_private_routes(browser_client):
    from mayinsa.interfaces import oauth

    client, user = browser_client
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"
    assert client.get("/app/api/bootstrap").status_code == 401
    assert client.post("/login", data={"email": user["email"], "password": "correct horse battery",
                                       "csrf": "forged"}).status_code == 403
    headers = sign_in(client, user)
    page = client.get("/app")
    assert page.status_code == 200 and "Your memory." in page.text
    assert page.headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert any(cookie.name == oauth._SESSION_COOKIE and cookie.has_nonstandard_attr("HttpOnly")
               for cookie in client.cookies.jar)
    # A browser session does not become a credential on the machine API.
    assert client.get("/v1/projects").status_code == 401
    assert client.post("/app/api/logout").status_code == 403
    assert client.post("/app/api/logout", headers={**headers, "Origin": "https://attacker.example"}).status_code == 403
    client.post("/app/api/logout", headers=headers, follow_redirects=False)
    assert client.get("/app/api/bootstrap").status_code == 401


def test_browser_edit_preserves_history_and_archive(browser_client, project):
    client, user = browser_client
    headers = sign_in(client, user)
    service.create_type(project, "decisions")
    created = client.post("/app/api/memories", headers=headers, json={
        "project": project, "type": "decisions", "content": "The dashboard uses a project sidebar.",
        "metadata": {"topic": "Navigation"}})
    assert created.status_code == 200
    memory_id = created.json()["id"]
    assert client.patch(f"/app/api/memories/{memory_id}", json={"content": "Updated content."}).status_code == 403
    edited = client.patch(f"/app/api/memories/{memory_id}", headers=headers,
                          json={"content": "The dashboard uses a searchable project sidebar.", "metadata": {"area": "UX"}})
    assert edited.status_code == 200
    new_id = edited.json()["id"]
    # without paged=true the first page comes as a bare list: a page loaded before
    # paging existed still reads it
    rows = client.get(f"/app/api/memories/{new_id}/history").json()
    assert len(rows) == 2 and {row["id"] for row in rows} == {memory_id, new_id}
    assert rows[0]["metadata"] == {"topic": "Navigation", "area": "UX"}
    listing = client.get("/app/api/memories", params={"project": project}).json()
    assert listing["total"] == 1 and listing["items"][0]["id"] == new_id
    # rows carry what agents name and the lifecycle the user set: one item, two versions
    row = listing["items"][0]
    assert (row["item_no"], row["origin"]) == (1, "user") and {r["item_no"] for r in rows} == {1}
    rejected = client.patch(f"/app/api/memories/{new_id}", headers=headers,
                            json={"content": "The dashboard uses a searchable project sidebar.",
                                  "metadata": {"blob": "z" * 9000}})
    assert rejected.status_code == 400 and "metadata too large" in rejected.json()["detail"]
    duplicate = service.remember(project=project, type="decisions", niche=None,
                                 content="Navigation stays consistent across desktop and phone layouts.")
    conflict = client.patch(f"/app/api/memories/{new_id}", headers=headers,
                            json={"content": "Navigation stays consistent across desktop and phone layouts."})
    assert conflict.status_code == 400 and "already contains" in conflict.json()["detail"]
    assert client.get(f"/app/api/memories/{new_id}").json()["expired_at"] is None
    # Remove this independent collision target so the original archive checks stay scoped.
    service.forget(duplicate.id, force=True)
    assert client.post(f"/app/api/memories/{new_id}/archive", headers=headers).status_code == 200
    assert client.get("/app/api/memories", params={"project": project}).json()["total"] == 0
    assert client.get("/app/api/memories", params={"project": project, "state": "archived"}).json()["total"] == 2
    assert client.get("/app/api/memories/not-a-uuid").status_code == 400


def test_browser_edit_is_attributed_to_the_editor(browser_client, project):
    """An edit records who made it, not the memory's original author."""
    from mayinsa.db import fetch_one

    client, user = browser_client
    headers = sign_in(client, user)
    service.create_type(project, "decisions")
    original = service.remember(project=project, niche=None, type="decisions",
                                content="Releases ship on Tuesdays.", created_by="user:someone-else")
    edited = client.patch(f"/app/api/memories/{original.id}", headers=headers,
                          json={"content": "Releases ship on Wednesdays."})
    assert edited.status_code == 200
    row = fetch_one("SELECT created_by, source FROM fg_memories WHERE id = %s", (edited.json()["id"],))
    assert row["created_by"] == user["email"] and row["source"] == "dashboard"


def test_browser_writes_are_user_directed(browser_client, project):
    """The dashboard is the user acting directly: its writes and edits are never recorded
    as an agent's inference, even when they edit one."""
    from mayinsa.db import fetch_one

    client, user = browser_client
    headers = sign_in(client, user)
    service.create_type(project, "decisions")
    inferred = service.remember(project=project, niche=None, type="decisions",
                                content="Releases ship on Tuesdays.", origin="agent")
    edited = client.patch(f"/app/api/memories/{inferred.id}", headers=headers,
                          json={"content": "Releases ship on Thursdays."})
    created = client.post("/app/api/memories", headers=headers,
                          json={"project": project, "type": "decisions",
                                "content": "Hotfixes ship any day."})
    for resp in (edited, created):
        assert resp.status_code == 200, resp.text
        assert fetch_one("SELECT origin FROM fg_memories WHERE id = %s",
                         (resp.json()["id"],))["origin"] == "user"


def test_browser_search_and_pagination(browser_client, project):
    client, user = browser_client
    sign_in(client, user)
    service.create_type(project, "facts")
    for text in ["Growth target is 25% this quarter.", "The workspace uses keyboard navigation.", "Backups run every morning."]:
        service.remember(project=project, type="facts", niche=None, content=text)
    page = client.get("/app/api/memories", params={"project": project, "limit": 2}).json()
    second = client.get("/app/api/memories", params={"project": project, "limit": 2, "offset": 2}).json()
    assert page["total"] == 3 and len(page["items"]) == 2 and len(second["items"]) == 1
    assert not {row["id"] for row in page["items"]} & {row["id"] for row in second["items"]}
    literal = client.get("/app/api/memories", params={"project": project, "query": "%"}).json()
    assert literal["total"] == 1 and "25%" in literal["items"][0]["content"]
    assert client.get("/app/api/memories", params={"limit": 101}).status_code == 422


def test_refresh_survives_new_process_and_rejects_replay(browser_client):
    client, user = browser_client
    from mayinsa.interfaces import oauth
    client_id = client.post("/register", json={"client_name": "Restart test", "redirect_uris": ["https://example.com/callback"]}).json()["client_id"]
    from mayinsa.core import oauth_state
    oauth_state.approve(user["id"], client_id)
    refresh = oauth._mint_refresh(client_id, user["id"], "mcp")
    # A fresh interpreter has no shared Python state; it must read the database.
    script = """
import os
from mayinsa.interfaces import oauth
assert oauth._clients.get(os.environ['CHECK_CLIENT'])['client_name'] == 'Restart test'
assert oauth._refresh.get(os.environ['CHECK_REFRESH'])['sub'] == os.environ['CHECK_USER']
"""
    subprocess.run([sys.executable, "-c", script], check=True, capture_output=True,
                   env={**os.environ, "CHECK_CLIENT": client_id, "CHECK_REFRESH": refresh,
                        "CHECK_USER": user["id"]})
    wrong = client.post("/token", data={"grant_type": "refresh_token", "refresh_token": refresh, "client_id": "wrong"})
    assert wrong.status_code == 400
    renewed = client.post("/token", data={"grant_type": "refresh_token", "refresh_token": refresh, "client_id": client_id})
    assert renewed.status_code == 200 and renewed.json()["refresh_token"] != refresh
    assert client.post("/token", data={"grant_type": "refresh_token", "refresh_token": refresh, "client_id": client_id}).status_code == 400
    with tx() as cur:
        cur.execute("SELECT key FROM fg_oauth_state WHERE kind='refresh' AND data->>'sub'=%s", (user["id"],))
        keys = [row["key"] for row in cur.fetchall()]
    assert hashlib.sha256(renewed.json()["refresh_token"].encode()).hexdigest() in keys
    assert renewed.json()["refresh_token"] not in keys


def test_revoked_and_disabled_accounts_cannot_renew(browser_client):
    client, user = browser_client
    headers = sign_in(client, user)
    from mayinsa.interfaces import oauth
    from mayinsa.core import oauth_state
    cid = client.post("/register", json={"redirect_uris": ["https://example.com/callback"]}).json()["client_id"]
    oauth_state.approve(user["id"], cid)
    refresh = oauth._mint_refresh(cid, user["id"], "mcp")
    assert any(row["client_id"] == cid for row in client.get("/app/api/connections").json())
    assert client.delete(f"/app/api/connections/{cid}", headers=headers).status_code == 200
    assert not oauth_state.approved(user["id"], cid)
    assert client.post("/token", data={"grant_type": "refresh_token", "refresh_token": refresh, "client_id": cid}).status_code == 400
    second = oauth._mint_refresh(cid, user["id"], "mcp")
    accounts.set_active(user["email"], False)
    assert client.get("/app/api/bootstrap").status_code == 401
    assert client.post("/token", data={"grant_type": "refresh_token", "refresh_token": second, "client_id": cid}).status_code == 400


def test_project_creation_is_ready_for_first_memory(browser_client):
    client, user = browser_client
    headers = sign_in(client, user)
    title = "Workspace " + uuid.uuid4().hex[:8]
    created = client.post("/app/api/projects", headers=headers,
                          json={"title": title, "description": "A place for decisions."})
    assert created.status_code == 200
    slug = created.json()["slug"]
    try:
        taxonomy = client.get(f"/app/api/taxonomy/{slug}").json()
        # A new library starts from the default preset: somewhere to save rules, the
        # backlog and notes from its first memory on.
        assert {"preference", "decision", "idea", "task", "research"} <= {
            row["slug"] for row in taxonomy["types"]}
        category = client.post(f"/app/api/taxonomy/{slug}", headers=headers,
                               json={"name": "Design", "kind": "niche"})
        assert category.status_code == 200 and category.json()["slug"] == "design"
        # a type is created by what it holds; a rule type keeps rules short and keyed
        kind = client.post(f"/app/api/taxonomy/{slug}", headers=headers,
                           json={"name": "Principles", "kind": "type", "holds": "rule"})
        assert kind.status_code == 200
        assert (kind.json()["kind"], kind.json()["char_limit"], kind.json()["subject_keys"]) == (
            "rule", 400, ["topic"])
        assert client.post("/app/api/projects", headers=headers, json={"title": title}).status_code == 400
        gtm = client.post("/app/api/projects", headers=headers,
                          json={"title": title + " GTM", "preset": "gtm"})
        assert gtm.status_code == 200
        types = {row["slug"] for row in client.get(f"/app/api/taxonomy/{gtm.json()['slug']}").json()["types"]}
        assert {"content-ledger", "brand-voice", "claims"} <= types
        with tx() as cur:
            cur.execute("DELETE FROM fg_projects WHERE slug=%s", (gtm.json()["slug"],))
    finally:
        with tx() as cur:
            cur.execute("DELETE FROM fg_projects WHERE slug=%s", (slug,))



def test_the_library_reflects_the_item_model(browser_client, project):
    """The dashboard shows what the core knows: kinds as tabs, the backlog by status and
    ROI, a long body, links, and changes of status made by the user."""
    client, user = browser_client
    headers = sign_in(client, user)
    service.create_type(project, "rule", kind="rule", subject_keys=["topic"])
    why = "Why: three agencies asked for annual billing in September."
    keep = service.remember(project=project, niche=None, type="idea", fields={"impact": 5, "effort": 1, "confidence": 4},
                            content="Offer agencies a yearly plan at two months free.", body=why)
    low = service.remember(project=project, niche=None, type="idea", fields={"impact": 2, "effort": 4, "confidence": 2},
                           content="Publish a monthly AI-citation index for ecommerce brands.")
    copy = service.remember(project=project, niche=None, type="idea",
                            content="Agencies get the yearly plan with two months free.")
    proposal = service.remember(project=project, niche=None, type="rule", origin="agent",
                                content="Posts open with a question.", metadata={"topic": "hooks"})
    page = client.get("/app/api/memories", params={"project": project, "kind": "item", "sort": "roi",
                                                   "status": "unfinished"}).json()
    assert [row["id"] for row in page["items"][:2]] == [keep.id, low.id]
    assert (page["items"][0]["roi"], page["items"][0]["kind"], page["items"][0]["body_chars"]) == (20, "item", len(why))
    assert page["facets"] == {"item": 3, "rule": 1}
    # the reader gets the body and the item's links
    detail = client.get(f"/app/api/memories/{copy.id}").json()
    assert detail["links"] == {"possible_dup": [keep.item]} and detail["body"] is None
    assert client.get(f"/app/api/memories/{keep.id}").json()["body"].startswith("Why: three")
    assert client.get("/app/api/memories", params={"project": project, "query": keep.item}).json()["total"] == 1
    opened = client.get(f"/app/api/items/{project}/{keep.item[1:]}").json()
    assert opened["id"] == keep.id
    # the user marks done, merges a duplicate, and puts a proposal in force
    done = client.patch(f"/app/api/memories/{low.id}", headers=headers, json={"status": "done"})
    assert done.status_code == 200
    assert client.get("/app/api/memories", params={"project": project, "kind": "item",
                                                   "status": "unfinished"}).json()["total"] == 2
    merged = client.patch(f"/app/api/memories/{copy.id}", headers=headers, json={"merged_into": keep.item})
    assert merged.status_code == 200 and merged.json()["item"] == keep.item
    in_force = client.patch(f"/app/api/memories/{proposal.id}", headers=headers, json={"status": "active"})
    assert in_force.status_code == 200
    pack = service.context(project)
    assert "Posts open with a question." in {p.text for p in pack.pinned}
    assert client.patch(f"/app/api/memories/{keep.id}", headers=headers, json={}).status_code == 400
    assert client.get("/app/api/memories", params={"kind": "nope"}).status_code == 400


def test_an_edit_to_a_replaced_version_is_refused_not_saved_over(browser_client, project):
    """The reader edits the version it shows. An agent's newer version written meanwhile
    must not be silently overwritten by the user's stale edit."""
    client, user = browser_client
    headers = sign_in(client, user)
    first = service.remember(project=project, niche=None, type="idea",
                             content="Offer a referral bonus to agencies that bring two clients.")
    newer = service.update(first.item, project=project,
                           content="Offer a referral bonus to agencies that bring three clients.")
    stale = client.patch(f"/app/api/memories/{first.id}", headers=headers,
                         json={"content": "Offer a referral bonus to every agency."})
    assert stale.status_code == 409 and "changed or archived" in stale.json()["detail"]
    live = service.get_items([first.item], project=project).items[0]
    assert live.id == newer.id and live.summary.endswith("three clients.")


def test_an_item_merged_away_opens_as_itself_and_says_where_it_went(browser_client, project):
    client, user = browser_client
    headers = sign_in(client, user)
    keep = service.remember(project=project, niche=None, type="idea",
                            content="Offer agencies a yearly plan at two months free.")
    copy = service.remember(project=project, niche=None, type="idea",
                            content="Agencies get the yearly plan with two months free.")
    for status in ("active", "parked"):  # status-only versions: one wording in history
        copy = service.update(copy.item, project=project, status=status)
    assert client.patch(f"/app/api/memories/{copy.id}", headers=headers,
                        json={"merged_into": keep.item}).status_code == 200
    target = client.get(f"/app/api/items/{project}/{keep.item[1:]}").json()
    assert target["links"]["merged_from"] == [copy.item]
    # a link names the item, and following it leads to where it lives now ...
    assert client.get(f"/app/api/items/{project}/{copy.item[1:]}").json()["id"] == target["id"]
    # ... but "merged into this" opens the merged item itself, with the way back
    itself = client.get(f"/app/api/items/{project}/{copy.item[1:]}", params={"follow": "false"}).json()
    assert itself["id"] == copy.id and itself["expired_at"] is not None
    assert itself["links"] == {"merged_into": [keep.item]}
    assert client.get(f"/app/api/items/{project}/9999", params={"follow": "false"}).status_code == 404
    # the merge dialog says the text stays in the target's history: its Version history
    # tab lists the merged version, marked with the item it came from
    rows = client.get(f"/app/api/memories/{target['id']}/history").json()
    assert [(r["content"], r["merged_from"]) for r in rows] == [
        ("Agencies get the yearly plan with two months free.", int(copy.item[1:])),
        ("Offer agencies a yearly plan at two months free.", None)]
    # every row says where a merged item went, so a card can leave out its old status
    assert itself["merged_into_item"] == int(keep.item[1:]) and target["merged_into_item"] is None


def test_still_to_do_is_the_backlog_only(browser_client, project):
    client, user = browser_client
    sign_in(client, user)
    service.create_type(project, "rule", kind="rule", subject_keys=["topic"])
    service.remember(project=project, niche=None, type="rule", metadata={"topic": "replies"},
                     content="Reply to every comment within a day.")
    service.remember(project=project, niche=None, type="idea",
                     content="Run a webinar on AI citations for agency owners.")
    page = client.get("/app/api/memories", params={"project": project, "status": "unfinished"}).json()
    assert [row["kind"] for row in page["items"]] == ["item"] and page["total"] == 1


def test_a_rule_saved_without_a_key_is_explained_in_the_dashboards_words(browser_client, project):
    client, user = browser_client
    headers = sign_in(client, user)
    service.create_type(project, "rule", kind="rule", subject_keys=["topic"])
    unkeyed = client.post("/app/api/memories", headers=headers, json={
        "project": project, "type": "rule", "content": "Reply to every comment within a day."}).json()
    # the advice an agent gets (which metadata key, add the reason) reads as what it means
    # to the person here; the missing reason is not theirs to fix, so it isn't shown
    assert unkeyed["note"] == ("it has no key, so saving another one about the same thing "
                               "adds a second entry instead of replacing this one")
    assert [n["code"] for n in unkeyed["notes"]] == ["unkeyed", "no_reason"]
    keyed = client.post("/app/api/memories", headers=headers, json={
        "project": project, "type": "rule", "subject": "launch day",
        "content": "Launch posts go out on Tuesdays."}).json()
    assert keyed["note"] is None
    # the editor's Key field gives the unkeyed rule its key later; the row says whether
    # its type keeps one, so the field shows only where a key means something
    row = client.get(f"/app/api/memories/{unkeyed['id']}").json()
    assert (row["subject"], row["merge_mode"]) == (None, "canonical")
    edited = client.patch(f"/app/api/memories/{unkeyed['id']}", headers=headers,
                          json={"subject": "reply time"})
    assert edited.status_code == 200
    assert client.get(f"/app/api/memories/{edited.json()['id']}").json()["subject"] == "reply time"
    idea = service.remember(project=project, niche=None, type="idea",
                            content="Offer a reply-time guarantee to agencies.")
    assert client.get(f"/app/api/memories/{idea.id}").json()["merge_mode"] == "log"
    refused = client.patch(f"/app/api/memories/{idea.id}", headers=headers,
                           json={"subject": "guarantee"})
    assert refused.status_code == 400 and "keeps no key" in refused.json()["detail"]


def test_what_the_user_saves_here_reads_as_theirs_through_the_dashboard(browser_client, project):
    client, user = browser_client
    headers = sign_in(client, user)
    service.create_type(project, "rule", kind="rule", subject_keys=["topic"])
    saved = client.post("/app/api/memories", headers=headers, json={
        "project": project, "type": "rule", "subject": "launch day",
        "content": "Launch posts go out on Tuesdays."}).json()
    edited = client.patch(f"/app/api/memories/{saved['id']}", headers=headers, json={
        "content": "Launch posts go out on Tuesday mornings."}).json()
    rows = fetch_all("SELECT origin, client, created_by FROM fg_memories WHERE id = ANY(%s) "
                     "ORDER BY recorded_at", ([saved["id"], edited["id"]],))
    # not the browser's User-Agent: the dashboard, as the signed-in user
    assert rows == [{"origin": "user", "client": "dashboard", "created_by": user["email"]}] * 2
    pack = render.context(service.context(project))
    assert (f"\n{saved['item']} rule: Launch posts go out on Tuesday mornings. "
            f"[user {saved_on(edited['id'])} via dashboard]\n") in pack
    # the reader names the client the way an agent's line does
    from mayinsa import identity

    with identity.acting_as(identity.Caller(actor="token", client="claude-code/2.0.14 (cli)")):
        agent = service.remember(project=project, niche=None, type="rule", origin="agent",
                                 subject="reply time", content="Replies go out within a day.")
    assert client.get(f"/app/api/memories/{edited['id']}").json()["client"] == "dashboard"
    assert client.get(f"/app/api/memories/{agent.id}").json()["client"] == "claude-code"
    listed = client.get("/app/api/memories", params={"project": project}).json()["items"]
    assert {r["id"]: r["client"] for r in listed} == {edited["id"]: "dashboard",
                                                       agent.id: "claude-code"}


def test_clearing_a_title_or_field_in_the_editor_removes_it(browser_client, project):
    client, user = browser_client
    headers = sign_in(client, user)
    saved = service.remember(project=project, niche=None, type="idea",
                             content="Bundle the audit with onboarding for new agencies.",
                             metadata={"title": "Audit bundle", "owner": "ops"})
    edited = client.patch(f"/app/api/memories/{saved.id}", headers=headers,
                          json={"metadata": {"title": None, "owner": "ops"}})
    assert edited.status_code == 200
    assert client.get(f"/app/api/memories/{edited.json()['id']}").json()["metadata"] == {"owner": "ops"}


def test_a_long_history_comes_a_page_at_a_time_and_misses_nothing(browser_client, project):
    """Version history used to stop at the newest 100 rows, merged versions included, so
    a long-lived item lost its oldest versions from the tab."""
    from mayinsa.core import browser

    client, user = browser_client
    sign_in(client, user)
    item = service.remember(project=project, niche=None, type="idea",
                            content="Version 0 of the onboarding checklist idea.")
    for n in range(1, browser.HISTORY_PAGE + 20):
        item = service.update(item.item, project=project,
                              content=f"Version {n} of the onboarding checklist idea.")
    merged = service.remember(project=project, niche=None, type="idea",
                              content="Agencies get a guided onboarding checklist.")
    for status in ("active", "parked"):  # status-only versions: one wording in history
        merged = service.update(merged.item, project=project, status=status)
    service.update(merged.item, project=project, merged_into=item.item)

    pages, before = [], None
    for _ in range(10):  # two pages are expected; a position that never ends fails
        page = client.get(f"/app/api/memories/{item.id}/history",
                          params={"paged": "true", **({"before": before} if before else {})}).json()
        pages.append(page["versions"])
        before = page["before"]
        if before is None:
            break
    else:
        pytest.fail("the history never ended")
    rows = [r for page in pages for r in page]
    assert [len(p) for p in pages] == [browser.HISTORY_PAGE, 21]
    # every version once, newest first, the merged item's wording once
    expected = fetch_all("SELECT m.id::text AS id FROM fg_memories m JOIN fg_projects p ON p.id = m.project_id "
                         "WHERE p.slug = %s AND m.item_no = %s ORDER BY m.created_at DESC, m.id::text",
                         (project, int(item.item[1:])))
    own = [r["id"] for r in rows if r["merged_from"] is None]
    assert own == [r["id"] for r in expected] and len(own) == browser.HISTORY_PAGE + 20
    assert [r["content"] for r in rows if r["merged_from"] is not None] == [
        "Agencies get a guided onboarding checklist."]
    assert client.get(f"/app/api/memories/{item.id}/history",
                      params={"before": "garbage"}).status_code == 400
    # an item merged in between pages changes what older pages hold: the next page is
    # refused in words, never served with a gap
    first = client.get(f"/app/api/memories/{item.id}/history", params={"paged": "true"}).json()
    late = service.remember(project=project, niche=None, type="idea",
                            content="A late idea about onboarding calls for agencies.")
    service.update(late.item, project=project, merged_into=item.item)
    refused = client.get(f"/app/api/memories/{item.id}/history",
                         params={"paged": "true", "before": first["before"]})
    assert refused.status_code == 409 and "changed while you were reading" in refused.text


def test_an_item_forgotten_while_the_reader_opens_it_still_opens(browser_client, project,
                                                                monkeypatch):
    """The reader reads the version, then what the item adds (links, version count). An
    item forgotten between the two reads opens as it was read, without those extras,
    instead of failing. The forget is real, made by another session at that moment."""
    from mayinsa.core import browser

    client, user = browser_client
    sign_in(client, user)
    saved = service.remember(project=project, niche=None, type="idea",
                             content="Offer a migration call to agencies on the yearly plan.")
    read_version = browser.get_memory

    def forgotten_right_after_the_read(memory_id):
        row = read_version(memory_id)
        service.forget(saved.item, project=project)
        return row

    monkeypatch.setattr(browser, "get_memory", forgotten_right_after_the_read)
    opened = client.get(f"/app/api/memories/{saved.id}")
    assert opened.status_code == 200
    row = opened.json()
    assert (row["id"], row["expired_at"], row["links"], row["versions"]) == (
        saved.id, None, {}, None)
    monkeypatch.undo()
    # read again, it is what it is now: forgotten
    assert client.get(f"/app/api/memories/{saved.id}").json()["expired_at"] is not None


def test_dashboard_proposals_review_put_in_force_decline_and_agent_provenance(browser_client, project):
    """The Proposals review endpoint groups by department then agent, surfaces replaces
    targets and read-only decisions/dead-ends, counts open proposals in bootstrap, and
    confirms or declines proposals through the core chokepoints (audited, never deleted)."""
    from mayinsa import identity
    from mayinsa.db import fetch_one

    client, user = browser_client
    assert client.get("/app/api/proposals").status_code == 401
    headers = sign_in(client, user)

    service.create_niche(project, "support")
    existing = service.remember(
        project=project, niche=None, type="preference", origin="user",
        subject="escalation", content="Escalate outage tickets after 30 minutes.",
    )
    with identity.acting_as(identity.Caller(actor="k1", client="claude-code/2.0", agent="triage-bot")):
        counter = service.remember(
            project=project, niche="support", type="preference", origin="agent",
            subject="escalation", content="Escalate outage tickets after 10 minutes.",
            body="Customers churned when outages sat 30 minutes.",
        )
        decline_me = service.remember(
            project=project, niche="support", type="preference", origin="agent",
            subject="emoji", content="Use celebratory emoji on every resolved ticket.",
        )
        dead_end = service.remember(
            project=project, niche="support", type="dead-end", origin="agent",
            metadata={"approach": "auto-close-6h"},
            content="Auto-closing tickets after 6 hours doubled reopen volume.",
        )

    boot = client.get("/app/api/bootstrap").json()
    assert boot["proposals"]["total"] >= 2
    assert boot["proposals"]["recent"] >= 2

    # Agent provenance is present on library reads and version history too
    mem_row = client.get(f"/app/api/memories/{decline_me.id}").json()
    assert mem_row["agent"] == "triage-bot" and mem_row["client"] == "claude-code"

    digest = client.get("/app/api/proposals", params={"project": project}).json()
    assert digest["total_proposed"] == 2
    assert digest["older_proposed"] == 0
    by_id = {i["id"]: i for g in digest["groups"] for a in g["agents"] for i in a["items"]}
    assert by_id[counter.id]["agent"] == "triage-bot"
    assert by_id[counter.id]["replaces"]["item"] == existing.item
    assert by_id[counter.id]["body"] == "Customers churned when outages sat 30 minutes."
    assert by_id[decline_me.id]["department"] == "support"
    assert [d["id"] for d in digest["dead_ends"]] == [dead_end.id]
    assert client.get("/app/api/proposals", params={"since": "not-a-window"}).status_code == 400

    # One-click Put in force -> replaces existing rule through _confirm_proposal
    confirmed = client.patch(f"/app/api/memories/{counter.id}", headers=headers,
                             json={"status": "active"})
    assert confirmed.status_code == 200
    assert confirmed.json()["item"] == existing.item
    confirmed_row = fetch_one("SELECT origin, client, agent, status FROM fg_memories WHERE id = %s",
                              (confirmed.json()["id"],))
    assert confirmed_row == {"origin": "user", "client": "dashboard", "agent": None, "status": "active"}

    # Stale proposal edit after confirmation is refused (409)
    stale = client.patch(f"/app/api/memories/{counter.id}", headers=headers,
                         json={"status": "retired"})
    assert stale.status_code == 409

    # One-click Decline -> status='retired', audited, never deleted
    declined = client.patch(f"/app/api/memories/{decline_me.id}", headers=headers,
                            json={"status": "retired"})
    assert declined.status_code == 200
    declined_id = declined.json()["id"]
    declined_row = fetch_one(
        "SELECT status, expired_at, origin, client, agent FROM fg_memories WHERE id = %s",
        (declined_id,),
    )
    assert declined_row == {
        "status": "retired", "expired_at": None,
        "origin": "user", "client": "dashboard", "agent": None,
    }
    audit = fetch_one(
        "SELECT action, actor FROM fg_audit_log WHERE memory_id = %s",
        (declined_id,),
    )
    assert audit == {"action": "decline_proposal", "actor": user["email"]}

    # Proposals queue for this project is now empty
    after = client.get("/app/api/proposals", params={"project": project}).json()
    assert after["total_proposed"] == 0 and after["groups"] == []

    # Cache-busting includes icons.svg so newly added symbols (like #inbox) never render blank
    html_page = client.get("/app").text
    assert "/assets/icons.svg?v=" in html_page
    assert 'href="/assets/icons.svg#' not in html_page

