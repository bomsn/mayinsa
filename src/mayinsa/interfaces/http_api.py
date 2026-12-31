"""FastAPI HTTP interface. Mounts the MCP server at /mcp on the SAME port (one nginx
upstream). All business logic lives in core.service; endpoints are thin.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import replace
from urllib.parse import parse_qs

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from .. import extensions, names
from ..config import Settings, get_settings
from ..core import hygiene, refs, render, service
from ..core.errors import Conflict, MemError, NotFound, ServerOnly
from ..identity import Caller, acting_as
from ..logging_cfg import configure_logging
from ..models_writes import RememberEntry
from ..ratelimit import allow, allow_auth_ip, allow_ip
from . import account_pages, app_entry, closed_door, entrance, notices, oauth, readiness, web_pages
from .browser_headers import BrowserHeadersMiddleware
from .http_calls import (
    default_project as _caller_default_project,
    project_of as _resolve_project,
    run as _run,
)
from .http_requests import (
    ContextReq,
    CreateProjectReq,
    CreateTypeReq,
    GetReq,
    ItemForgetReq,
    ItemUpdateReq,
    ListReq,
    RememberReq,
    SearchReq,
)
from .lifespan import lifespan
from .mcp_server import build_mcp, streamable_app
from .request_log import RequestLogMiddleware

logger = logging.getLogger(names.APP)

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0", ""}


# --------------------------------------------------------------------------- #
# Auth (pure-ASGI so it also guards the mounted /mcp app). Fail-closed only when
# a token is configured; disabled for local dev when API_TOKEN is empty.
# --------------------------------------------------------------------------- #


# Public paths: OAuth discovery/flow endpoints and health must never require a token
# (they ARE the auth bootstrap). Everything under these prefixes is exempt.
_PUBLIC_PREFIXES = (
    "/.well-known/", "/authorize", "/oauth/", "/signup", "/token", "/register", "/health",
    "/login", "/verify-email", "/resend-verification", "/forgot-password", "/reset-password",
)

# Public but auth-sensitive: no bearer token can be required (they ARE the auth
# bootstrap), but they must still be IP-throttled so login/signup/registration can't be
# brute-forced or used to flood the in-memory OAuth stores. Discovery + health stay open, and
# /token counts for itself (oauth_tokens): only what it refused.
_THROTTLED_PUBLIC = (
    "/authorize", "/oauth/", "/signup", "/register", "/login",
    "/verify-email", "/resend-verification", "/forgot-password", "/reset-password",
)
_STRICT_AUTH_PUBLIC = (
    "/login", "/oauth/login", "/oauth/signup", "/verify-email",
    "/resend-verification", "/forgot-password", "/reset-password", "/oauth/consent",
)


async def _may_try(path: str, method: str | None, client_ip: str, its_own: tuple[str, ...]) -> bool:
    """Auth-bootstrap endpoints skip the bearer check but are still IP-throttled. The strict
    brute-force bucket applies only to POST submissions, never harmless GETs."""
    if not path.startswith(_THROTTLED_PUBLIC + its_own):
        return True
    strict = method == "POST" and path.startswith(_STRICT_AUTH_PUBLIC + its_own)
    return await asyncio.to_thread(allow_auth_ip if strict else allow_ip, client_ip)


async def _may_ask(connection: str | None, client_ip: str) -> bool:
    """Everybody who uses ChatGPT comes from the same few addresses. So a sign-in we issued, which
    nobody can make up, counts for its own account and app, before anything is looked up. The
    rest counts for its address until it is known who asks."""
    return await (asyncio.to_thread(allow, connection) if connection
                  else asyncio.to_thread(allow_ip, client_ip))


def _counted_as(caller: Caller, token: str) -> str:
    """Never a piece of the secret itself."""
    by_key = caller.actor and caller.actor.startswith("agent-key:")
    return caller.actor if by_key else hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


class BearerAuthMiddleware:
    def __init__(self, app, token: str | None, protected: tuple[str, ...]) -> None:
        self.app = app
        self.token = token
        self.protected = protected

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        # The MCP app is mounted at /mcp with its route at "/", so a bare POST to
        # exactly "/mcp" would 307-redirect to "/mcp/". Hosted connectors drop the
        # Authorization header on that hop and fail. Normalize in-place so the
        # authenticated request reaches the app directly, no redirect.
        if path == "/mcp":
            scope["path"] = "/mcp/"
            scope["raw_path"] = b"/mcp/"
            path = "/mcp/"
        headers = dict(scope.get("headers") or [])
        presented = headers.get(b"authorization", b"").decode("latin1")
        # Use ASGI scope['client'] (set from trusted proxy hops via --proxy-headers); never
        # trust raw X-Real-IP / X-Forwarded-For directly lest an attacker spoof them.
        client_ip = (scope.get("client") or ("unknown", 0))[0]
        its_own = entrance.now().paths
        if scope.get("method") == "OPTIONS" or path.startswith(_PUBLIC_PREFIXES + its_own):
            if await _may_try(path, scope.get("method"), client_ip, its_own):
                await self.app(scope, receive, send)
            else:
                await notices.answer(notices.TOO_MANY, scope)(scope, receive, send)
            return
        protected = any(path.startswith(p) for p in self.protected)

        user_agent = headers.get(b"user-agent", b"").decode("latin1")[:120].strip() or None
        caller = Caller(client=render.external_client(user_agent))
        if protected:
            connection = await asyncio.to_thread(app_entry.connection, presented)
            if not await _may_ask(connection, client_ip):
                await notices.answer(notices.TOO_MANY, scope)(scope, receive, send)
                return
            if self.token or presented:
                # Accept the static shared secret (Claude Code), a hosted per-agent key
                # (fg_agent_keys), OR an issued OAuth JWT (ChatGPT / Claude connectors).
                # Even in local dev with API_TOKEN="", an explicit Authorization header is
                # verified so agent keys work (and revoked keys 401).
                # Offloaded to the worker pool so DB-backed agent-key auth never blocks
                # the asyncio event loop.
                entered = await app_entry.enter(presented, user_agent, scope, receive, send)
                if entered is None:
                    return
                verified, tok = entered
                if not connection and not await asyncio.to_thread(allow, _counted_as(verified, tok)):
                    await notices.answer(notices.TOO_MANY, scope)(scope, receive, send)
                    return
                caller = replace(verified,
                                 client=render.external_client(verified.client or user_agent))
                if verified.user_id:
                    scope["mayinsa_user_id"] = verified.user_id
        with acting_as(caller):
            if protected:
                await app_entry.heard_from()
            await self.app(scope, receive, send)


class _SafeAssetsFiles(StaticFiles):
    async def get_response(self, path: str, scope):
        if path.lower().endswith((".html", ".htm")):
            return Response("Not Found", status_code=404)
        resp = await super().get_response(path, scope)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "same-origin"
        resp.headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'none'"
        qs = parse_qs(scope.get("query_string", b"").decode("latin1"))
        resp.headers["Cache-Control"] = (
            "public, max-age=31536000, immutable" if qs.get("v") else "public, max-age=3600"
        )
        return resp


# The fields one entry carries (batch.ENTRY_FIELDS): a single remember passes them
# straight through; with entries, none of them may be given at the top level.
_ENTRY_ARGS = set(RememberEntry.model_fields)


def _refuse_exposed(settings: Settings) -> None:
    # Fail closed: refuse to boot exposed (non-local domain) with auth disabled.
    # DNS-rebinding protection is intentionally off on the premise that the bearer
    # token guards access — so an empty token on a public domain must not silently
    # leave every route (including hard-delete) open. Escape hatch: ALLOW_INSECURE.
    if not settings.api_token and settings.domain not in _LOCAL_HOSTS and not settings.allow_insecure:
        raise RuntimeError(
            f"API_TOKEN is empty but DOMAIN='{settings.domain}' is not local. "
            f"Set API_TOKEN, or set ALLOW_INSECURE=1 to override (NOT recommended)."
        )


def _add_pages(app: FastAPI, installed: tuple[extensions.Extension, ...]) -> None:
    for extension in installed:  # first: its pages stand in for some of these
        logger.info("extension: %s", extension.name)
        extension.register_routes(app)
    app.include_router(account_pages.router)
    app.mount("/assets", _SafeAssetsFiles(directory=web_pages.ASSETS), name="assets")


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    logger.info("%s config: %s", names.APP, settings.redacted())
    for problem in settings.problems:  # given, but unusable: the default applies
        logger.warning("setting: %s", problem)

    _refuse_exposed(settings)
    installed = extensions.load(settings)

    app = FastAPI(title=names.APP, version=names.release(), lifespan=lifespan)
    # The SDK's session manager is single-use, so every app gets one of its own.
    mcp = build_mcp(reconnect=closed_door.link())
    app.state.mcp = mcp
    closed_door.open_on(app)
    # Accounts and OAuth keep their state in Postgres. On a SQLite store the
    # memory service (MCP, /v1) is served alone, behind the static bearer token.
    if settings.uses_sqlite:
        logger.info("SQLite store: serving MCP and /v1 only; accounts and OAuth need Postgres")
    else:
        _add_pages(app, installed)

    @app.exception_handler(MemError)
    async def memory_error(request: Request, exc: MemError):
        status = (404 if isinstance(exc, NotFound) else 409 if isinstance(exc, Conflict)
                  else 501 if isinstance(exc, ServerOnly) else 400)
        return JSONResponse({"detail": str(exc)}, status_code=status)

    if not settings.uses_sqlite:
        app.add_middleware(BrowserHeadersMiddleware)

    # OAuth 2.1 endpoints (discovery, DCR, authorize/consent, token) at the root, so
    # hosted connectors (ChatGPT, Claude Desktop/web/cowork) can authenticate.
    if settings.oauth_active:
        app.include_router(oauth.router)
    elif not settings.uses_sqlite:
        @app.get("/signup")
        async def signup_redirect():
            return RedirectResponse("/login?mode=signup", status_code=302)

    app.include_router(readiness.router)

    @app.post("/v1/context")
    async def context(req: ContextReq):
        project = _resolve_project(req.project)
        return await _run(service.context, project, niche=req.area, type=req.type,
                          hint=req.hint, budget_tokens=req.budget)

    @app.post("/v1/remember")
    async def remember(req: RememberReq):
        project = _resolve_project(req.project)
        common = dict(source="api", create_missing=req.create_missing)
        if req.entries:
            single = req.model_dump(include=_ENTRY_ARGS, exclude_none=True)
            if single:
                raise HTTPException(400, "pass entries, or one entry's fields "
                                         f"({', '.join(sorted(single))}), not both")
            return {"results": await _run(service.remember_many, project,
                                          [e.model_dump(exclude_unset=True) for e in req.entries],
                                          **common)}
        if not req.type or not req.content:
            raise HTTPException(400, "pass type and content (or entries)")
        return await _run(service.remember, project=project,
                          **req.for_core(include=_ENTRY_ARGS), **common)

    @app.post("/v1/update")
    async def update_item(req: ItemUpdateReq):
        project, (item_ref, merged_into) = refs.apply_default_project(
            req.project, _caller_default_project(), [req.item, req.merged_into],
        )
        payload = req.for_core(exclude={"item", "project", "merged_into"})
        return await _run(service.update, item_ref, project=project, merged_into=merged_into,
                          source="api", **payload)

    @app.post("/v1/forget")
    async def forget_item(req: ItemForgetReq):
        project, (item_ref,) = refs.apply_default_project(
            req.project, _caller_default_project(), [req.item],
        )
        return await _run(service.forget, item_ref, project=project, force=req.hard,
                          reason=req.reason)

    @app.post("/v1/list")
    async def list_(req: ListReq):
        project = hygiene.given(req.project)
        given = sorted(k for k, v in req.model_dump(exclude={"project"}).items()
                       if hygiene.given(v) is not None
                       and not (k == "sort" and v == "newest"))
        if project is None and given:
            project = _caller_default_project()
        if project is None:
            if given:
                raise HTTPException(400, f"{', '.join(given)}: pass a project; without one, "
                                         "list returns the projects")
            return await _run(service.list_projects)
        return await _run(service.list_items, project, **req.for_core(exclude={"project"}))

    @app.post("/v1/search")
    async def search(req: SearchReq):
        project = _resolve_project(req.project)
        return await _run(service.search, project, req.query,
                          **req.for_core(exclude={"project", "query"}))

    @app.post("/v1/get")
    async def get(req: GetReq):
        project, items_ = refs.apply_default_project(
            req.project, _caller_default_project(), req.items,
        )
        return await _run(service.get_items, items_, project=project,
                          history=req.history, budget=req.budget, cursor=req.cursor)

    @app.get("/v1/projects")
    async def projects():
        return await _run(service.list_projects)

    @app.post("/v1/projects")
    async def create_project(req: CreateProjectReq):
        return await _run(service.create_project, req.slug, req.title, req.description,
                          req.preset)

    @app.get("/v1/projects/{project}/areas")
    async def areas(project: str):
        return await _run(service.list_niches, project)

    @app.get("/v1/projects/{project}/types")
    async def types(project: str):
        return await _run(service.list_types, project)

    @app.post("/v1/types")
    async def create_type(req: CreateTypeReq):
        return await _run(service.create_type, req.project, req.slug,
                          surfacing_policy=req.surfacing_policy, merge_mode=req.merge_mode,
                          subject_keys=req.subject_keys, priority=req.priority,
                          digest_n=req.digest_n, char_limit=req.char_limit,
                          description=req.description)

    # MCP mounted on the same port; nginx proxies one upstream.
    app.mount("/mcp", streamable_app(mcp))
    app.add_middleware(BearerAuthMiddleware, token=settings.api_token, protected=("/mcp", "/v1"))
    app.add_middleware(RequestLogMiddleware)
    return app


app = create_app()


def run() -> None:
    import uvicorn

    settings = get_settings()
    uvicorn.run(app, host=settings.host, port=settings.port, log_level=settings.log_level.lower())


if __name__ == "__main__":
    run()
