"""FastAPI HTTP interface. Mounts the MCP server at /mcp on the SAME port (one nginx
upstream). All business logic lives in core.service; endpoints are thin.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import re
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Annotated, Any
from urllib.parse import parse_qs

import anyio
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, BeforeValidator
from pydantic_core import PydanticUseDefault

from .. import names
from ..config import get_settings
from ..core import hygiene, refs, render, service
from ..core.errors import Conflict, InvalidInput, MemError, NotFound, ServerOnly
from ..identity import Caller, acting_as
from ..identity import current as current_caller
from ..logging_cfg import configure_logging, request_id_var
from ..migrate import check_schema_compatible
from ..models import RememberEntry, RememberResult
from ..store.postgres import text_locale_warning
from ..ratelimit import allow, allow_auth_ip, allow_ip
from . import oauth, dashboard
from .mcp_server import build_mcp, streamable_app
from .oauth import bearer_caller

logger = logging.getLogger(names.APP)

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0", ""}

@contextlib.asynccontextmanager
async def _lifespan(app: FastAPI):
    settings = get_settings()
    # Bound the DB-connection footprint: every request offloads to this executor via
    # asyncio.to_thread, and each worker thread holds one Postgres connection. Capping
    # it protects the SHARED Postgres (max_connections) from a request burst.
    loop = asyncio.get_running_loop()
    executor = ThreadPoolExecutor(max_workers=settings.max_workers, thread_name_prefix=f"{names.APP}-db")
    loop.set_default_executor(executor)
    anyio.to_thread.current_default_thread_limiter().total_tokens = settings.max_workers
    try:
        await asyncio.to_thread(check_schema_compatible, strict=False)
        # pg_trgm's prefilter depends on the database's locale; a SQLite store
        # prefilters with the same Python the core scores with.
        if not settings.uses_sqlite:
            locale_problem = await asyncio.to_thread(text_locale_warning)
            if locale_problem:
                logger.warning(locale_problem)
    except Exception:  # noqa: BLE001 - a diagnostic must not block boot
        logger.warning("startup database diagnostics failed", exc_info=True)
    async with contextlib.AsyncExitStack() as stack:
        await stack.enter_async_context(app.state.mcp.session_manager.run())
        try:
            yield
        finally:
            executor.shutdown(wait=False)


async def _run(fn, *args, **kwargs):
    result = await _call(fn, *args, **kwargs)
    if isinstance(result, BaseModel):
        return result.model_dump()
    return result


async def _call(fn, *args, **kwargs):
    """A core call off the event loop; a core refusal becomes its HTTP status."""
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except NotFound as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except InvalidInput as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Conflict as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ServerOnly as e:
        raise HTTPException(status_code=501, detail=str(e)) from e
    except MemError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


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
# brute-forced or used to flood the in-memory OAuth stores. Discovery + health stay open.
_THROTTLED_PUBLIC = (
    "/authorize", "/oauth/", "/signup", "/token", "/register", "/login",
    "/verify-email", "/resend-verification", "/forgot-password", "/reset-password",
)
_STRICT_AUTH_PUBLIC = (
    "/login", "/oauth/login", "/oauth/signup", "/verify-email",
    "/resend-verification", "/forgot-password", "/reset-password",
    "/register", "/token", "/oauth/consent",
)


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
        presented = headers.get(b"authorization", b"").decode()
        # Use ASGI scope['client'] (set from trusted proxy hops via --proxy-headers); never
        # trust raw X-Real-IP / X-Forwarded-For directly lest an attacker spoof them.
        client_ip = (scope.get("client") or ("unknown", 0))[0]
        if scope.get("method") == "OPTIONS" or any(path.startswith(p) for p in _PUBLIC_PREFIXES):
            # Auth-bootstrap endpoints skip the bearer check but are still IP-throttled.
            # Strict brute-force bucket applies only to POST submissions, never harmless GETs.
            if any(path.startswith(p) for p in _THROTTLED_PUBLIC):
                is_strict_post = (
                    scope.get("method") == "POST"
                    and any(path.startswith(p) for p in _STRICT_AUTH_PUBLIC)
                )
                ip_ok = await asyncio.to_thread(
                    allow_auth_ip if is_strict_post else allow_ip, client_ip,
                )
                if not ip_ok:
                    await _send_rate_limited(send, path, headers)
                    return
            await self.app(scope, receive, send)
            return
        protected = any(path.startswith(p) for p in self.protected)

        user_agent = headers.get(b"user-agent", b"").decode()[:120].strip() or None
        caller = Caller(client=render.external_client(user_agent))
        if protected:
            if not await asyncio.to_thread(allow_ip, client_ip):
                await _send_rate_limited(send, path, headers)
                return
            if self.token or presented:
                # Accept the static shared secret (Claude Code), a hosted per-agent key
                # (fg_agent_keys), OR an issued OAuth JWT (ChatGPT / Claude connectors).
                # Even in local dev with API_TOKEN="", an explicit Authorization header is
                # verified so dashboard-created agent keys work (and revoked keys 401).
                # Offloaded to the worker pool so DB-backed agent-key auth never blocks
                # the asyncio event loop.
                tok = presented[7:] if presented.startswith("Bearer ") else ""
                verified = await asyncio.to_thread(bearer_caller, tok) if tok else None
                if verified is None:
                    wa = oauth.www_authenticate().encode() if get_settings().oauth_active else b"Bearer"
                    await _send_json(send, 401, {"detail": "missing or invalid bearer token"},
                                     extra_headers=[(b"www-authenticate", wa)])
                    return
                rl_id = (verified.actor if verified.actor and verified.actor.startswith("agent-key:")
                         else hashlib.sha256(tok.encode("utf-8")).hexdigest()[:16])
                if not await asyncio.to_thread(allow, rl_id):
                    await _send_rate_limited(send, path, headers)
                    return
                caller = Caller(actor=verified.actor,
                                user_id=verified.user_id,
                                client=render.external_client(verified.client or user_agent),
                                agent=verified.agent,
                                default_niche=verified.default_niche,
                                default_project=verified.default_project)
                if verified.user_id:
                    scope["mayinsa_user_id"] = verified.user_id
        with acting_as(caller):
            await self.app(scope, receive, send)


_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


class RequestLogMiddleware:
    """Propagate a safe X-Request-ID and emit concise request logs without buffering bodies."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = dict(scope.get("headers") or [])
        raw_rid = headers.get(b"x-request-id", b"").decode("latin1").strip()
        req_id = raw_rid if _REQUEST_ID_RE.match(raw_rid) else secrets.token_hex(8)
        token = request_id_var.set(req_id)
        method = scope.get("method", "GET")
        path = scope.get("path", "")
        status_holder = [500]
        t0 = time.perf_counter()

        async def send_with_rid(message):
            if message["type"] == "http.response.start":
                status_holder[0] = int(message.get("status", 200))
                hdrs = [(k, v) for k, v in message.get("headers", []) if k.lower() != b"x-request-id"]
                hdrs.append((b"x-request-id", req_id.encode("ascii")))
                message["headers"] = hdrs
            await send(message)

        try:
            await self.app(scope, receive, send_with_rid)
        finally:
            ms = round((time.perf_counter() - t0) * 1000, 2)
            lvl = logging.DEBUG if path == "/health" else logging.INFO
            logger.log(
                lvl,
                "%s %s -> %s (%.2fms)",
                method,
                path,
                status_holder[0],
                ms,
                extra={
                    "method": method,
                    "path": path,
                    "status": status_holder[0],
                    "ms": ms,
                    "user_id": scope.get("mayinsa_user_id"),
                },
            )
            request_id_var.reset(token)


async def _send_json(send, status: int, body: dict, extra_headers=None) -> None:
    import json

    payload = json.dumps(body).encode()
    headers = [(b"content-type", b"application/json"),
               (b"content-length", str(len(payload)).encode())]
    headers.extend(extra_headers or [])
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": payload})


async def _send_rate_limited(send, path: str, req_headers: dict[bytes, bytes]) -> None:
    if not (path.startswith("/v1") or path.startswith("/mcp") or path.startswith("/app/api/")):
        accept = req_headers.get(b"accept", b"").decode("latin1").lower()
        wants_html = (
            "text/html" in accept
            or "application/xhtml+xml" in accept
            or path in dashboard._BROWSER_PATHS
            or path in ("/authorize", "/signup")
        )
        if wants_html:
            html_bytes = dashboard._RATE_LIMIT_HTML.encode("utf-8")
            headers = [
                (b"content-type", b"text/html; charset=utf-8"),
                (b"content-length", str(len(html_bytes)).encode()),
                (b"retry-after", b"60"),
                *[(k.lower().encode("latin1"), v.encode("latin1"))
                  for k, v in dashboard._RATE_LIMIT_HEADERS.items()],
            ]
            await send({"type": "http.response.start", "status": 429, "headers": headers})
            await send({"type": "http.response.body", "body": html_bytes})
            return
    await _send_json(send, 429, {"detail": "rate limit exceeded"},
                     extra_headers=[(b"retry-after", b"60")])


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


# --------------------------------------------------------------------------- #
# Request models
# --------------------------------------------------------------------------- #


def _blank_is_default(value: Any) -> Any:
    if isinstance(value, str) and not value.strip():
        raise PydanticUseDefault()
    return value


# A number some clients send as "" (they fill every optional field): "not given", as on
# MCP (mcp_server._count), so the field takes its default instead of failing the call.
Count = Annotated[int, BeforeValidator(_blank_is_default)]


class ContextReq(BaseModel):
    project: str | None = None
    niche: str | None = None
    type: str | None = None
    hint: str | None = None
    budget: Count | None = None


class RememberReq(BaseModel):
    project: str | None = None
    type: str | None = None
    content: str | None = None
    niche: str | None = None
    metadata: dict | None = None
    subject: str | None = None
    external_id: str | None = None
    body: str | None = None
    fields: dict | None = None
    status: str | None = None
    origin: str | None = None
    supersedes: str | None = None
    entries: list[RememberEntry] | None = None  # up to 25, each with its own result
    allow_sensitive: bool = False
    allow_meta: bool = False
    create_missing: bool = False


class ItemUpdateReq(BaseModel):
    item: str  # '#12' (with project), 'global#12', or any version id
    project: str | None = None
    content: str | None = None
    body: str | None = None
    metadata: dict | None = None
    fields: dict | None = None
    status: str | None = None
    niche: str | None = None
    merged_into: str | None = None
    origin: str | None = None
    subject: str | None = None  # the item's key
    create_missing: bool = False
    allow_sensitive: bool = False
    allow_meta: bool = False


class ItemForgetReq(BaseModel):
    item: str
    project: str | None = None
    reason: str | None = None
    hard: bool = False


class ListReq(BaseModel):
    project: str | None = None  # none: the projects
    kind: str | None = None
    type: str | None = None
    status: str | None = None
    niche: str | None = None
    agent: str | None = None
    since: str | None = None
    stage: str | None = None
    claimed_by: str | None = None
    sort: str = "newest"
    group_by: str | None = None
    cursor: str | None = None
    budget: Count | None = None


class BoardClaimReq(BaseModel):
    project: str | None = None
    item: str
    ttl_minutes: Count | None = None
    note: str | None = None
    stage: str | None = None
    blocked_on: str | None = None


class BoardStageReq(BaseModel):
    project: str | None = None
    item: str
    stage: str
    blocked_on: str | None = None
    note: str | None = None


class BoardReleaseReq(BaseModel):
    project: str | None = None
    item: str
    note: str | None = None


class BoardNoteReq(BaseModel):
    project: str | None = None
    item: str
    note: str


class HandoffSendReq(BaseModel):
    project: str | None = None
    body: str
    item: str | None = None
    niche: str | None = None
    to_agent: str | None = None
    ttl_hours: Count | None = None


class HandoffAckReq(BaseModel):
    id: str
    project: str | None = None


class SearchReq(BaseModel):
    project: str | None = None
    query: str
    kind: str | None = None
    type: str | None = None
    niche: str | None = None
    status: str | None = None
    include_superseded: bool = False
    limit: Count = 10


class GetReq(BaseModel):
    items: list[str]
    project: str | None = None
    history: bool = False
    budget: Count | None = None
    cursor: str | None = None


class RecallReq(BaseModel):
    project: str
    query: str | None = None
    niche: str | None = None
    type: str | None = None
    limit: int = 10


class FindClaimsReq(BaseModel):
    project: str
    topic: str
    include_superseded: bool = True


class LogEntryReq(BaseModel):
    project: str
    date: str | None = None
    platform: str | None = None
    identity: str | None = None
    lever: str | None = None
    topic: str | None = None
    claim: str | None = None
    number: str | None = None
    link_placement: str | None = None
    outcome: str | None = None
    niche: str | None = None
    external_id: str | None = None


class UpdateReq(BaseModel):
    content: str | None = None
    metadata: dict | None = None
    allow_sensitive: bool = False
    allow_meta: bool = False


class CreateProjectReq(BaseModel):
    slug: str
    title: str | None = None
    description: str | None = None
    preset: str | None = None


class CreateTypeReq(BaseModel):
    project: str
    slug: str
    surfacing_policy: str = "on_query"
    merge_mode: str = "log"
    subject_keys: list[str] | None = None
    priority: int = 100
    digest_n: int = 5
    char_limit: int | None = None
    description: str | None = None


# The fields one entry carries (memories.ENTRY_FIELDS): a single remember passes them
# straight through; with entries, none of them may be given at the top level.
_ENTRY_ARGS = ("type", "content", "niche", "metadata", "subject", "external_id", "body",
               "fields", "status", "origin", "supersedes")
# When the old routes were deprecated (RFC 9745: '@' + epoch seconds): 2026-10-10, the
# release that served their successors (a client reads it as the day they stopped being
# the current API, so it is the deploy, not the day the change was written).
_DEPRECATED_SINCE = "@1791590400"


_DEPRECATED_ROUTES = (("/v1/recall", "/v1/search"), ("/v1/find_claims", "/v1/search"),
                      ("/v1/log_entry", "/v1/remember"), ("/v1/update/", "/v1/update"),
                      ("/v1/forget/", "/v1/forget"))


def _deprecated_successor(path: str) -> str | None:
    for old, successor in _DEPRECATED_ROUTES:
        if path == old or (old.endswith("/") and path.startswith(old)):
            return successor
    return None


def _deprecation_headers(successor: str) -> dict[str, str]:
    return {"Deprecation": _DEPRECATED_SINCE, "Link": f'<{successor}>; rel="successor-version"'}


async def _run_deprecated(response: Response, route: str, successor: str, fn, *args, **kwargs):
    """A deprecated route: same behaviour as before, its answer (success or error) marked
    with what replaced it, and the call logged so the route is removed only once nobody
    calls it any more."""
    caller = current_caller()
    logger.warning("deprecated HTTP route %s called (actor=%s, client=%s)", route,
                   caller.actor if caller else None, caller.client if caller else None)
    headers = _deprecation_headers(successor)
    try:
        result = await _call(fn, *args, **kwargs)
    except HTTPException as e:
        raise HTTPException(e.status_code, e.detail, headers={**(e.headers or {}), **headers}) from e
    response.headers.update(headers)
    # the answer these routes always gave: a write result without the keys added since
    if isinstance(result, RememberResult):
        return result.as_legacy()
    return result.model_dump() if isinstance(result, BaseModel) else result


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    logger.info("%s config: %s", names.APP, settings.redacted())
    for problem in settings.problems:  # given, but unusable: the default applies
        logger.warning("setting: %s", problem)

    # Fail closed: refuse to boot exposed (non-local domain) with auth disabled.
    # DNS-rebinding protection is intentionally off on the premise that the bearer
    # token guards access — so an empty token on a public domain must not silently
    # leave every route (including hard-delete) open. Escape hatch: ALLOW_INSECURE.
    if not settings.api_token and settings.domain not in _LOCAL_HOSTS and not settings.allow_insecure:
        raise RuntimeError(
            f"API_TOKEN is empty but DOMAIN='{settings.domain}' is not local. "
            f"Set API_TOKEN, or set ALLOW_INSECURE=1 to override (NOT recommended)."
        )

    app = FastAPI(title=names.APP, version=names.release(), lifespan=_lifespan)
    # The SDK's session manager is single-use. Each app owns its own manager so
    # recreating an app never inherits a stopped manager from an earlier instance.
    mcp = build_mcp()
    mcp_app = streamable_app(mcp)
    app.state.mcp = mcp
    # The dashboard, accounts and OAuth keep their state in Postgres. On a SQLite store the
    # memory service (MCP, /v1) is served alone, behind the static bearer token.
    if settings.uses_sqlite:
        logger.info("SQLite store: serving MCP and /v1 only; the dashboard, accounts and "
                    "OAuth need Postgres")
    else:
        app.include_router(dashboard.router)
        app.mount("/assets", _SafeAssetsFiles(directory=dashboard.ASSETS), name="dashboard-assets")

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError):
        # Body validation fails before a deprecated route's handler runs: mark and log
        # that answer too, so removal still waits until nobody calls the route.
        response = await request_validation_exception_handler(request, exc)
        successor = _deprecated_successor(request.url.path)
        if successor:
            caller = current_caller()
            logger.warning("deprecated HTTP route %s called (actor=%s, client=%s)",
                           request.url.path, caller.actor if caller else None,
                           caller.client if caller else None)
            response.headers.update(_deprecation_headers(successor))
        return response

    @app.exception_handler(MemError)
    async def memory_error(request: Request, exc: MemError):
        status = (404 if isinstance(exc, NotFound) else 409 if isinstance(exc, Conflict)
                  else 501 if isinstance(exc, ServerOnly) else 400)
        return JSONResponse({"detail": str(exc)}, status_code=status)

    if not settings.uses_sqlite:
        app.add_middleware(dashboard.BrowserHeadersMiddleware)

    # OAuth 2.1 endpoints (discovery, DCR, authorize/consent, token) at the root, so
    # hosted connectors (ChatGPT, Claude Desktop/web/cowork) can authenticate.
    if settings.oauth_active:
        app.include_router(oauth.router)
    elif not settings.uses_sqlite:
        @app.get("/signup")
        async def signup_redirect():
            return RedirectResponse("/login?mode=signup", status_code=302)

    @app.get("/health")
    async def health():
        # Unauthenticated liveness probe: minimal, no config/domain disclosure.
        return {"status": "ok"}

    def _caller_default_project() -> str | None:
        caller = current_caller()
        return hygiene.given(caller.default_project) if caller else None

    def _resolve_project(given: str | None) -> str:
        project = hygiene.given(given) or _caller_default_project()
        if project is None:
            raise HTTPException(400, "pass project (or use an agent key with a default project)")
        return project

    @app.post("/v1/context")
    async def context(req: ContextReq):
        project = _resolve_project(req.project)
        return await _run(service.context, project, niche=req.niche, type=req.type,
                          hint=req.hint, budget_tokens=req.budget)

    @app.post("/v1/remember")
    async def remember(req: RememberReq):
        project = _resolve_project(req.project)
        common = dict(source="api", allow_sensitive=req.allow_sensitive,
                      allow_meta=req.allow_meta, create_missing=req.create_missing)
        if req.entries:
            single = req.model_dump(include=set(_ENTRY_ARGS), exclude_none=True)
            if single:
                raise HTTPException(400, "pass entries, or one entry's fields "
                                         f"({', '.join(sorted(single))}), not both")
            return {"results": await _run(service.remember_many, project,
                                          [e.model_dump(exclude_unset=True) for e in req.entries],
                                          **common)}
        if not req.type or not req.content:
            raise HTTPException(400, "pass type and content (or entries)")
        return await _run(service.remember, project=project,
                          **req.model_dump(include=set(_ENTRY_ARGS)), **common)

    @app.post("/v1/update")
    async def update_item(req: ItemUpdateReq):
        project, (item_ref, merged_into) = refs.apply_default_project(
            req.project, _caller_default_project(), [req.item, req.merged_into],
        )
        payload = req.model_dump(exclude={"item", "project", "merged_into"})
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
        return await _run(service.list_items, project,
                          **req.model_dump(exclude={"project"}))

    @app.post("/v1/search")
    async def search(req: SearchReq):
        project = _resolve_project(req.project)
        return await _run(service.search, project, req.query,
                          **req.model_dump(exclude={"project", "query"}))

    @app.post("/v1/get")
    async def get(req: GetReq):
        project, items_ = refs.apply_default_project(
            req.project, _caller_default_project(), req.items,
        )
        return await _run(service.get_items, items_, project=project,
                          history=req.history, budget=req.budget, cursor=req.cursor)

    @app.get("/v1/board")
    async def board_show(
        project: str | None = None,
        niche: str | None = None,
        stage: str | None = None,
        agent: str | None = None,
        item: str | None = None,
        include_done: bool = False,
    ):
        proj = _resolve_project(project)
        return await _run(service.board_show, proj, niche=niche, stage=stage,
                          agent=agent, item=item, include_done=include_done)

    @app.post("/v1/board/claim")
    async def board_claim(req: BoardClaimReq):
        proj, (item_ref,) = refs.apply_default_project(
            req.project, _caller_default_project(), [req.item],
        )
        return await _run(service.board_claim, proj, item_ref,
                          ttl_minutes=req.ttl_minutes, note=req.note,
                          stage=req.stage, blocked_on=req.blocked_on)

    @app.post("/v1/board/stage")
    async def board_stage(req: BoardStageReq):
        proj, (item_ref,) = refs.apply_default_project(
            req.project, _caller_default_project(), [req.item],
        )
        return await _run(service.board_stage, proj, item_ref, req.stage,
                          blocked_on=req.blocked_on, note=req.note)

    @app.post("/v1/board/release")
    async def board_release(req: BoardReleaseReq):
        proj, (item_ref,) = refs.apply_default_project(
            req.project, _caller_default_project(), [req.item],
        )
        return await _run(service.board_release, proj, item_ref, note=req.note)

    @app.post("/v1/board/note")
    async def board_note(req: BoardNoteReq):
        proj, (item_ref,) = refs.apply_default_project(
            req.project, _caller_default_project(), [req.item],
        )
        return await _run(service.board_note, proj, item_ref, req.note)

    @app.get("/v1/handoff")
    async def handoff_list(
        project: str | None = None, niche: str | None = None, item: str | None = None,
        to_agent: str | None = None, from_agent: str | None = None,
        include_acked: bool = False, include_expired: bool = False,
        limit: int = 50,
    ):
        proj = _resolve_project(project)
        return await _run(
            service.handoff_list, proj, niche=niche, item=item, to_agent=to_agent,
            from_agent=from_agent, include_acked=include_acked,
            include_expired=include_expired, limit=limit,
        )

    @app.post("/v1/handoff/send")
    async def handoff_send(req: HandoffSendReq):
        if hygiene.given(req.item) is not None:
            proj, (item_ref,) = refs.apply_default_project(
                req.project, _caller_default_project(), [req.item],
            )
        else:
            proj, item_ref = _resolve_project(req.project), None
        return await _run(
            service.handoff_send, proj, req.body, item=item_ref, niche=req.niche,
            to_agent=req.to_agent, ttl_hours=req.ttl_hours,
        )

    @app.post("/v1/handoff/ack")
    async def handoff_ack(req: HandoffAckReq):
        # Never narrow a note UUID to default_project unless project was explicitly passed.
        return await _run(service.handoff_ack, req.id, project=hygiene.given(req.project))

    # ---- deprecated: the routes the endpoints above replaced. Same behaviour as before;
    # a Deprecation header (RFC 9745) and a successor link say what to use instead.

    @app.post("/v1/recall")
    async def recall(req: RecallReq, response: Response):
        return await _run_deprecated(response, "/v1/recall", "/v1/search", service.recall,
                                     req.project, niche=req.niche, type=req.type,
                                     query=req.query, limit=req.limit)

    @app.post("/v1/find_claims")
    async def find_claims(req: FindClaimsReq, response: Response):
        return await _run_deprecated(response, "/v1/find_claims", "/v1/search",
                                     service.find_claims, req.project, req.topic,
                                     include_superseded=req.include_superseded)

    @app.post("/v1/log_entry")
    async def log_entry(req: LogEntryReq, response: Response):
        return await _run_deprecated(response, "/v1/log_entry", "/v1/remember",
                                     service.log_entry, **req.model_dump(), source="api")

    @app.post("/v1/update/{memory_id}")
    async def update(memory_id: str, req: UpdateReq, response: Response):
        return await _run_deprecated(response, "/v1/update/{memory_id}", "/v1/update",
                                     service.update, memory_id, content=req.content,
                                     metadata=req.metadata, allow_sensitive=req.allow_sensitive,
                                     allow_meta=req.allow_meta, source="api")

    @app.post("/v1/forget/{memory_id}")
    async def forget(memory_id: str, response: Response, force: bool = False):
        return await _run_deprecated(response, "/v1/forget/{memory_id}", "/v1/forget",
                                     service.forget, memory_id, force=force)

    @app.get("/v1/projects")
    async def projects():
        return await _run(service.list_projects)

    @app.post("/v1/projects")
    async def create_project(req: CreateProjectReq):
        return await _run(service.create_project, req.slug, req.title, req.description,
                          req.preset)

    @app.get("/v1/projects/{project}/niches")
    async def niches(project: str):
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
    app.mount("/mcp", mcp_app)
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
