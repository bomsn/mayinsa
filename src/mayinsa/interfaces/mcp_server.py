"""MCP server (primary interface). Tools are thin async wrappers over the core.

Uses the official SDK's ``mcp.server.mcpserver.MCPServer`` (v2; NOT the third-party
``fastmcp`` package). Served stateless so it scales horizontally with no sticky
sessions — every tool is an independent request/response call. Blocking core calls
are offloaded to a worker thread so the event loop stays responsive.

Seven tools: ``context``, ``remember``, ``update``, ``list``, ``search_memory``, ``get`` and
``forget``, with those an extension adds. They answer in compact text (``core/render.py``), the one
form every client shows the model, and report failures as tool errors.
"""

from __future__ import annotations

import contextvars
import functools
import inspect
import re
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import PlainValidator, WithJsonSchema

from .. import identity as _identity
from .. import extensions, extras, names
from ..core import hygiene, refs, render, render_writes, service, workspaces
from ..core.errors import MemError
from ..local import binding as _binding
from ..local import calls
from ..local.calls import CallLog
from ..models_writes import RememberEntry
from . import instructions, turns
from .hosted_tools import hosted, hosted_server
from .plain_schema import PlainServer
from .tool_args import CHANGE, READ, WRITE, Count, count as _count
from .with_more import with_more

if TYPE_CHECKING:  # the HTTP app's type; the stdio server never builds one
    from starlette.applications import Starlette


class Readiness:
    """Whether the store is ready for this build. The first attempt to prepare it
    (``local.startup``) runs on a thread while the server already answers
    ``initialize``: a client gives a starting server little time (Codex: 10 s by
    default), and preparing can mean waiting for another session's migration or
    backing up a large file. A tool call waits for that attempt; after a failure, the
    next call tries again (its cause may have passed: another session's long data step,
    a file put right), so one bad start never leaves a session that only says "not
    ready". ``prepare(first)`` returns the problem, or None once the store is ready."""

    # How often a waiting call looks at the attempt in flight: waiting this way, a call
    # the client cancels or abandons stops at once, holds no thread, and never starts an
    # attempt of its own later.
    POLL_SECONDS = 0.05

    def __init__(self, prepare: Callable[[bool], str | None]) -> None:
        self._prepare = prepare
        self._lock = threading.Lock()
        self._attempt: threading.Event | None = None  # set when the attempt in flight ends
        self._ready = False
        self._tried = False
        self.problem: str | None = None

    def start(self) -> threading.Event:
        """The attempt in flight, or (none in flight, the store not ready) a new one on a
        daemon thread: it never keeps the process alive once the client has gone."""
        with self._lock:
            if self._ready:
                done = threading.Event()
                done.set()
                return done
            if self._attempt is None:
                self._attempt = threading.Event()
                first, self._tried = not self._tried, True
                threading.Thread(target=self._run, args=(self._attempt, first),
                                 name="store-prepare", daemon=True).start()
            return self._attempt

    def _run(self, attempt: threading.Event, first: bool) -> None:
        try:
            problem = self._prepare(first)
        except BaseException as e:  # noqa: BLE001 - prepare reports its own failures
            problem = f"{type(e).__name__}: {e}"
        with self._lock:
            self.problem = problem
            self._ready = problem is None
            self._attempt = None
        attempt.set()

    # The longest one call waits for an attempt in flight: under the minute a client
    # gives a call (Codex: tool_timeout_sec 60), so the agent hears why in words rather
    # than a timeout. The attempt goes on; the next call waits for it again.
    CALL_WAIT_SECONDS = 45.0

    async def wait(self, limit: float | None = None) -> str | None:
        """None once the store is ready, else why it isn't (an attempt that just failed;
        the next call starts another), or that it is still being prepared after
        ``limit`` seconds."""
        attempt = self.start()
        # a deadline on the clock: summing the polls' nominal lengths runs late (each
        # sleep takes longer than asked, about 15% on Windows), past a client's minute
        deadline = None if limit is None else time.monotonic() + limit
        while not attempt.is_set():
            if deadline is not None and time.monotonic() >= deadline:
                return (f"the store is still being prepared (waited {int(limit)}s: another "
                        "process may be migrating or importing into it); call again shortly")
            await anyio.sleep(self.POLL_SECONDS)
        with self._lock:
            return None if self._ready else self.problem


@dataclass(frozen=True)
class Local:
    """A local server (stdio, one per agent session): how to find the project its
    folder is bound to (looked up per call, so `bind` takes effect in a running
    session), whether its store is ready, and optional pinned agent handle and area."""

    locate: Callable[[], _binding.Binding]
    ready: Readiness
    calls: CallLog | None = None  # where each tool call's counts go (local/calls.py)
    agent: str | None = None
    niche: str | None = None


def _local_instructions(local: Local) -> str:
    b = local.locate()
    if b.project:
        state = (f'This folder is bound to project "{b.project}": leave project out to use '
                 "it, or name another one.")
    elif b.error:
        state = (f"This folder's project binding can't be read; pass project, and tell the "
                 f"user to run `{names.APP} doctor`.")
    else:
        state = ("No project is bound to this folder: pass project, or ask the user to run "
                 f"`{names.APP} bind <project>` here.")
    extras = []
    if local.agent:
        extras.append(f'Agent handle: "{local.agent}".')
    if local.niche:
        extras.append(f'Area: "{local.niche}" (context() and remember() use it unless you name '
                      'another; area="/" is the whole project).')
    suffix = (" " + " ".join(extras)) if extras else ""
    return f"This memory lives on this machine. {state}{suffix}\n\n{instructions.SERVER_INSTRUCTIONS}"


class _LocalSession:
    """Every request of a local session: the caller is whoever runs this machine,
    through the client that started the server (its clientInfo, as a User-Agent names a
    remote one), plus any agent handle and area pinned at startup."""

    def __init__(self, *, agent: str | None = None, niche: str | None = None) -> None:
        self._agent = agent
        self._niche = niche

    async def __call__(self, ctx: Any, call_next: Callable[[Any], Any]) -> Any:
        params = ctx.session.client_params
        info = params.client_info if params is not None else None
        client = None
        if info is not None and info.name:
            client = f"{info.name}/{info.version}" if info.version else info.name
        caller = _identity.Caller(
            actor=names.LOCAL_ACTOR,
            client=render.external_client(client),
            agent=self._agent,
            default_niche=self._niche,
        )
        with _identity.acting_as(caller):
            return await call_next(ctx)


def _string_or_none(value: Any) -> str | None:
    if value is None or isinstance(value, str):
        return value
    raise ValueError("project must be a string")


# A project that may be left out. Annotated `str`, not `str | None`: the SDK parses a
# string argument as JSON whenever its annotation isn't exactly str, which would turn a
# project named "null" into "left out" (and so the bound project). The validator still
# takes null, and the published schema is an optional string's, as on every other tool.
_OPTIONAL_PROJECT = Annotated[str, PlainValidator(_string_or_none), WithJsonSchema(
    {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None})]


def _project_optional(resolve: Callable[[str | None, bool], str]) -> Callable:
    """A local server's tools may leave ``project`` out: the folder's bound project
    fills it (``resolve(given, creating)``; a call that may create it, remember with
    create_missing, doesn't need it to exist). Only the signature the client sees
    changes (and every argument becomes keyword-only, which is how MCP passes them); a
    server's tools keep it required."""

    def wrap(fn: Callable) -> Callable:
        sig = inspect.signature(fn, eval_str=True)
        params = [(p.replace(annotation=_OPTIONAL_PROJECT, default=None)
                   if p.name == "project" else p).replace(kind=inspect.Parameter.KEYWORD_ONLY)
                  for p in sig.parameters.values()]

        @functools.wraps(fn)
        async def tool(**kwargs: Any) -> Any:
            try:
                kwargs["project"] = resolve(kwargs.get("project"),
                                            bool(kwargs.get("create_missing")))
            except MemError as e:
                raise ToolError(f"{type(e).__name__}: {e}") from e
            return await fn(**kwargs)

        tool.__signature__ = sig.replace(parameters=params)
        return tool

    return wrap


def _gated(ready: Readiness) -> Callable:
    """A local tool runs once the store is ready, and otherwise says why, in words, as
    its own error. It sits inside the tool, after the SDK has found the tool and
    validated the arguments, so a wrong call is told so at once instead of waiting."""

    def wrap(fn: Callable) -> Callable:
        @functools.wraps(fn)
        async def tool(**kwargs: Any) -> Any:
            problem = await ready.wait(Readiness.CALL_WAIT_SECONDS)
            if problem:
                raise ToolError(f"StoreNotReady: {problem}; the user can run "
                                f"`{names.APP} doctor`")
            return await fn(**kwargs)

        tool.__signature__ = inspect.signature(fn, eval_str=True)
        return tool

    return wrap


async def _text(fn: Callable[..., Any], render_fn: Callable[[Any], str], *args: Any,
                **kwargs: Any) -> str:
    """Run a core call and render its result; a core refusal (or an install without the
    extra a store needs) is a tool error, which the client hands the model with this text."""
    try:
        result = await turns.in_thread(workspaces.run_operating, fn, *args, **kwargs)
    except (MemError, extras.MissingExtra) as e:
        raise ToolError(f"{type(e).__name__}: {e}") from e
    call = _CALL.get()
    if call is not None:  # a logged call: what the result returned and left out
        call.update(calls.counts(result))
    return render_fn(result)


# The call a local server is logging (set by _recorded), for _text to add the counts of
# the result it renders.
_CALL: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "fg_logged_call", default=None)
_ERROR_KIND = re.compile(r"^([A-Za-z][A-Za-z0-9]*): ")


def _subclasses(cls: type) -> set[str]:
    return {cls.__name__}.union(*(_subclasses(c) for c in cls.__subclasses__()))


# What a logged error may be called: the core's refusals and the server's own words; a
# tool's argument refusal ("update: ...") is a ToolError, never a word of its message.
_ERROR_KINDS = frozenset(_subclasses(MemError) | {"StoreNotReady", "MissingExtra"})


def _recorded(log: CallLog, name: str) -> Callable:
    """A local tool whose every call is logged: its name, its arguments' names, how it ended, how
    long it took, how much it returned, what _text counts. Never a value."""

    def wrap(fn: Callable) -> Callable:
        signature = inspect.signature(fn, eval_str=True)
        # the SDK passes every argument, defaults included: "given" is what differs
        defaults = {p.name: p.default for p in signature.parameters.values()}

        @functools.wraps(fn)
        async def tool(**kwargs: Any) -> Any:
            caller = _identity.current()
            call: dict[str, Any] = {
                # the client's own words, bounded as every read shows them (render)
                "tool": name, "client": render.client_label(caller.client) if caller else None,
                **({"agent": caller.agent} if caller and caller.agent else {}),
                "args": sorted(k for k, v in kwargs.items()
                               if v not in (None, "", [], {}) and v != defaults.get(k))}
            token = _CALL.set(call)
            started = time.perf_counter()
            try:
                out = await fn(**kwargs)
            except BaseException as e:
                kind = _ERROR_KIND.match(str(e)) if isinstance(e, ToolError) else None
                named = kind.group(1) if kind and kind.group(1) in _ERROR_KINDS else None
                call.update(ok=False, error=named or type(e).__name__)
                raise
            else:
                call.update(ok=True, chars=len(out))
            finally:
                call["ms"] = round((time.perf_counter() - started) * 1000, 1)
                _CALL.reset(token)
                # off the event loop; a cancelled call is logged too (a short, bounded write)
                with anyio.CancelScope(shield=True):
                    await anyio.to_thread.run_sync(log.record, call)
            return out

        tool.__signature__ = signature
        return tool

    return wrap


def streamable_app(mcp: MCPServer) -> Starlette:
    """The MCP endpoint as an ASGI app, for mounting at ``/mcp``.

    The route is "/" so the mounted endpoint is exactly "/mcp" (not "/mcp/mcp").
    DNS-rebinding Host validation defends *localhost* MCP servers from malicious web
    pages; this is a REMOTE service guarded by a bearer token and fronted by nginx
    (which forwards the real Host), so that protection only causes 421s behind the
    proxy. It is off; the bearer token is the real access control.
    """
    return mcp.streamable_http_app(
        streamable_http_path="/", stateless_http=True, json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )


def build_mcp(local: Local | None = None, *, reconnect: str | None = None) -> MCPServer:
    """The tools. ``reconnect``: where the person of an app goes that lost its connection.
    ``local`` makes a local server: ``project`` may be left out (the folder's binding fills it),
    and the caller is this machine's user."""
    if local is None:
        mcp = hosted_server(instructions.hosted(reconnect))

        def _hosted_default_project() -> str | None:
            caller = _identity.current()
            return hygiene.given(caller.default_project) if caller else None

        def _fill_blank_project(fn: Callable) -> Callable:
            """Hosted tools keep ``project`` required in their JSON schema, while a blank
            string from a per-agent key falls back to the key's ``default_project``."""
            @functools.wraps(fn)
            async def tool(**kwargs: Any) -> Any:
                if hygiene.given(kwargs.get("project")) is None:
                    default = _hosted_default_project()
                    if default is not None:
                        kwargs["project"] = default
                return await fn(**kwargs)

            tool.__signature__ = inspect.signature(fn, eval_str=True)
            return tool

        def resolve_project(given: str | None) -> str:
            p = hygiene.given(given)
            if p is not None:
                return p
            default = _hosted_default_project()
            if default is not None:
                return default
            return given or ""

        project_arg = _fill_blank_project

        def scope(project: str | None,
                  item_refs: Iterable[str | None]) -> tuple[str | None, list[str | None]]:
            return refs.apply_default_project(project, _hosted_default_project(), item_refs)
    else:
        mcp = PlainServer(names.APP, instructions=_local_instructions(local),
                          version=names.release(),
                          middleware=[_LocalSession(agent=local.agent, niche=local.niche)])
        def resolve(given: str | None, creating: bool) -> str:
            bound = local.locate()
            slug = _binding.project(bound, given)
            if not creating:
                _binding.bound_exists(bound, given, slug)
            return slug

        def resolve_project(given: str | None) -> str:
            try:
                return resolve(given, False)
            except MemError as e:
                raise ToolError(f"{type(e).__name__}: {e}") from e

        project_arg = _project_optional(resolve)

        def scope(project: str | None,
                  item_refs: Iterable[str | None]) -> tuple[str | None, list[str | None]]:
            try:
                bound = local.locate()
                scoped, refs_ = _binding.scope_refs(bound, project, item_refs)
                if scoped is not None:
                    _binding.bound_exists(bound, project, scoped)
                return scoped, refs_
            except MemError as e:
                raise ToolError(f"{type(e).__name__}: {e}") from e

    def tool(title: str, annotations: ToolAnnotations, name: str | None = None) -> Callable:
        """``mcp.tool``: a hosted server counts its calls; a local one waits for the store
        and logs them (outermost: a call's time includes the wait)."""

        def add(fn: Callable) -> Callable:
            called = name or fn.__name__
            register = mcp.tool(called, title=title, description=inspect.getdoc(fn),
                                annotations=annotations.model_copy(update={"title": title}),
                                structured_output=False)
            return register(around(called, with_more(called, fn, resolve_project)))

        def around(name: str, fn: Callable) -> Callable:
            if local is None:
                return hosted(name, fn)
            fn = _gated(local.ready)(fn)
            return fn if local.calls is None else _recorded(local.calls, name)(fn)

        return add

    # ------------------------------------------------------------------ the tools

    @tool("Get what matters for a task", READ)
    @project_arg
    async def context(
        project: str,
        area: str | None = None,
        type: str | None = None,
        hint: str | None = None,
        budget: Count = None,
    ) -> str:
        """Get the rules and decisions this person saved for what you are about to do. Call it when
        you start work on one of their projects.

        `hint`: one sentence on what you are about to do. `area`: only when the work belongs to
        one part of the project, such as "website/blog"; its rules come on top of the project's
        ("/": the whole project, where a part of it is set for you).

        `type` narrows it to one type. `budget` (tokens) sizes what is not a rule; 0 gives the
        rules alone."""
        return await _text(service.context, render.context, project, niche=area, type=type,
                           hint=hint, budget_tokens=_count(budget, "budget"))

    @tool("Save a memory", WRITE)
    @project_arg
    async def remember(
        project: str,
        type: str | None = None,
        content: str | None = None,
        area: str | None = None,
        metadata: dict | None = None,
        subject: str | None = None,
        external_id: str | None = None,
        title: str | None = None,
        body: str | None = None,
        fields: dict | None = None,
        status: str | None = None,
        origin: str | None = None,
        supersedes: str | None = None,
        check_on: str | None = None,
        said: str | None = None,
        entries: list[RememberEntry] | None = None,
        create_missing: bool = False,
    ) -> str:
        """Save one thing worth knowing next month: a rule, a decision, a fact, or something that
        failed. Use it when the person corrects you, says how they want something, settles a choice,
        or an approach fails. Not for work to be done, a passing mood, or an exception for one time.
        Never the conversation itself, passwords, keys, card or ID numbers, or health records.

        `type`: one of those context() lists; each says what belongs in it.
        `title`: the whole point as a sentence, up to 80 characters. For something that failed,
        say so: "Don't glaze the tart before it has cooled".
        `content`: one thing, one to three plain sentences, for somebody who knows only the
        project's name: what holds, and where it stops.
        `body`: the reason, if they gave one.
        `said`: the person's own words, copied exactly.
        `subject`: what it is about in one or two words, such as "pricing": a later one about the
        same replaces it.
        `area`: only when it holds for one part of the project.
        project="global" for what holds in all their projects.
        `origin`: "user" if they said it or agreed, otherwise "agent".
        `supersedes`: "#12" when this takes the place of that one.
        `check_on`: a day such as "2027-03-01" or "+90d", for a fact that will go out of date.

        For an idea: `status` (open, parked, done, dropped) and `fields` {impact, effort,
        confidence}, 1 to 5. `entries`: up to 25 at once. A new project, type or area needs
        create_missing=true.

        The answer may ask you to reword, or name what this repeats or contradicts. Settle it at
        once with update(): only you still know what you meant."""
        one = dict(type=type, content=content, niche=area, metadata=metadata, subject=subject,
                   external_id=external_id, title=title, body=body, fields=fields,
                   status=status, origin=origin, supersedes=supersedes, check_on=check_on, said=said)
        common = dict(source="mcp", create_missing=create_missing)
        if entries:
            if any(hygiene.given(v) is not None for v in one.values()):
                raise ToolError("remember: pass entries, or the fields of one, not both")
            return await _text(service.remember_many,
                               lambda rs: render_writes.remembered_many(rs, project), project,
                               [e.model_dump(exclude_unset=True) for e in entries], **common)
        if not type or not content:
            raise ToolError("remember: pass type and content (or entries)")
        return await _text(service.remember, lambda r: render_writes.remembered(r, project),
                           project=project, **one, **common)

    @tool("Change a memory", CHANGE)
    async def update(
        item: str,
        project: str | None = None,
        content: str | None = None,
        title: str | None = None,
        body: str | None = None,
        metadata: dict | None = None,
        fields: dict | None = None,
        status: str | None = None,
        area: str | None = None,
        merged_into: str | None = None,
        origin: str | None = None,
        subject: str | None = None,
        check_on: str | None = None,
        said: str | None = None,
        create_missing: bool = False,
    ) -> str:
        """Change something saved, by its number: "#12", or "global#12". What you don't pass stays
        as it is, and the old version is kept. Change only the part that changed.
        status="retired" when a rule no longer holds at all.

        `title`, `content`, `body`, `said`, `area`, `subject`, `check_on`: as in remember; "" clears
        a title, body or said, area="/" is the whole project, check_on="none" stops asking.
        `origin`: "user" when the person asked for this change; without it you can't change a rule
        of theirs or put one in force (status="active").
        `status` of an idea: open, active, parked, done, dropped. `fields` and `metadata`: null
        removes one.
        `merged_into`: "#7" when that one says the same; this one then leads there."""
        project, (item, merged_into) = scope(project, [item, merged_into])
        return await _text(service.update, lambda r: render_writes.remembered(r, project), item,
                           project=project, content=content, title=title, body=body,
                           metadata=metadata, fields=fields, status=status, niche=area, source="mcp",
                           merged_into=merged_into, origin=origin, subject=subject,
                           check_on=check_on, said=said, create_missing=create_missing)

    @tool("List memories or projects", READ, name="list")
    async def list_(
        project: str | None = None,
        kind: str | None = None,
        type: str | None = None,
        status: str | None = None,
        area: str | None = None,
        agent: str | None = None,
        since: str | None = None,
        sort: str = "newest",
        group_by: str | None = None,
        cursor: str | None = None,
        budget: Count = None,
    ) -> str:
        """Every memory that matches, counted, in pages. Without `project`: the projects.

        `kind`: rule, item (ideas, plans, tasks), record, note or document. `area`: with all under
        it. `status`: what is not finished, unless you name one ("open,parked", "suggested") or
        "all". `since`: "24h", "7d" or a date. `agent`: what that agent wrote.
        `sort`: newest, oldest, touched, roi (impact x confidence / effort) or one of these three.
        `group_by`: type, kind, status, area or agent, to count by. `budget`: tokens a page (2000);
        `cursor`: the next page."""
        filters = {"kind": kind, "type": type, "status": status, "area": area,
                   "agent": agent, "since": since, "group_by": group_by, "cursor": cursor,
                   "budget": budget,
                   "sort": None if sort == "newest" else sort}
        given = sorted(k for k, v in filters.items() if hygiene.given(v) is not None)
        if local is not None:  # a filtered list is of the bound project
            try:
                project = _binding.listing(local.locate(), project, given)
            except MemError as e:  # `type` is this tool's argument here, not the builtin
                raise ToolError(f"{e.__class__.__name__}: {e}") from e
        else:
            project = hygiene.given(project)
            if project is None and given:
                project = _hosted_default_project()
            if project is None and given:
                raise ToolError(f"list: {', '.join(given)} {'needs' if len(given) == 1 else 'need'} "
                                "a project; without one, list() shows the projects")
        if project is None:
            return await _text(service.list_projects, render.projects)
        return await _text(service.list_items, render.page, project, kind=kind, type=type,
                           status=status, niche=area, agent=agent, since=since, sort=sort,
                           group_by=group_by, cursor=cursor, budget=_count(budget, "budget"))

    @tool("Search memories", READ)
    @project_arg
    async def search_memory(
        project: str,
        query: str,
        kind: str | None = None,
        type: str | None = None,
        area: str | None = None,
        status: str | None = None,
        include_superseded: bool = False,
        limit: Count = 10,
    ) -> str:
        """What is known about something: memories with any word of `query`, the closest first,
        finished ones too. Use it before you publish a claim or try an approach.

        `area`: there and what holds above it. include_superseded=true: old versions too, to see
        what changed. `kind`, `type`, `status` as in list. `limit`: up to 50."""
        return await _text(service.search, render.search, project, query, kind=kind,
                           type=type, niche=area, status=status,
                           include_superseded=include_superseded,
                           limit=_count(limit, "limit", default=10))

    @tool("Read memories in full", READ)
    async def get(items: list[str] | str, project: str | None = None,
                  history: bool = False, budget: Count = None,
                  cursor: str | None = None) -> str:
        """All of up to 25 memories: ["#12", "global#3"]. history=true: every version, and what
        was merged into it.

        `budget`: tokens (10000, at most 12000); what doesn't fit is named. `cursor`: the rest of
        a long history."""
        refs_ = [items] if isinstance(items, str) else items
        project, refs_ = scope(project, refs_)
        return await _text(service.get_items, render.get, refs_, project=project,
                           history=history, budget=_count(budget, "budget"), cursor=cursor)

    @tool("Forget a memory", CHANGE)
    async def forget(
        item: str,
        project: str | None = None,
        reason: str | None = None,
        hard: bool = False,
    ) -> str:
        """Take back a memory that is wrong or should not be kept, "#12": nothing shows it again.
        For a rule that no longer holds, use update(status="retired").

        `reason` is kept. hard=true deletes every version for good, where the server allows it:
        only when the person asks for that."""
        project, (item,) = scope(project, [item])
        return await _text(service.forget, render.forgotten, item, project=project, force=hard,
                           reason=reason)

    if local is None:
        extensions.add_tools(extensions.ToolKit(tool=tool, project_of=resolve_project,
                                                scope=scope, text=_text))
    return mcp
