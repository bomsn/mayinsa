"""Database access: thread-local connections with UTC sessions and dict rows.

The core is synchronous (no LLM, no async framework needed). Async interfaces
(FastAPI, MCP) call the core via ``asyncio.to_thread``, so each worker thread keeps
one reused connection — pooling-like reuse without psycopg_pool's background worker
(which hangs on some Windows setups). Connections use autocommit; writes are wrapped
in explicit transactions via ``tx()`` so reads never leave an idle-in-transaction.
"""

from __future__ import annotations

import contextlib
import functools
import select
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import UUID

from . import extras, identity, metering
from .config import get_settings
from .core.errors import InvalidInput, ServerOnly

if TYPE_CHECKING:  # importing this module never needs the postgres extra; connecting does
    import psycopg

_local = threading.local()


@functools.lru_cache(maxsize=1)
def _counting_cursor() -> type[psycopg.Cursor]:
    """psycopg's cursor, telling the request being served about each of its queries."""
    import psycopg

    class CountingCursor(psycopg.Cursor):
        def execute(self, *args: Any, **kwargs: Any) -> CountingCursor:
            metering.count_query()
            return super().execute(*args, **kwargs)

    return CountingCursor


# A database that does not even refuse would hold every worker thread for as long as one
# try may take, and the queue behind them would outlast the web server's patience. So once
# a try has failed, one thread at a time tries again and the others are told at once.
CONNECT_SECONDS = 5
_TRY_AGAIN_SECONDS = 1.0
_failed_at: dict[str, float] = {}
_trying_again = threading.Lock()


def _connect(url: str) -> psycopg.Connection:
    import psycopg

    failed_at = _failed_at.get(url)
    if failed_at is not None and (time.monotonic() - failed_at < _TRY_AGAIN_SECONDS
                                  or not _trying_again.acquire(blocking=False)):
        raise psycopg.OperationalError("the database could not be reached a moment ago")
    # No server-side prepared statements: a cached plan for `SELECT *` fails with "cached
    # plan must not change result type" once a migration adds a column, and the build
    # still serving during a deploy (or after a rollback) would error on every such read
    # until restarted. These queries are cheap to plan; correctness across schema changes
    # matters more.
    try:
        conn = psycopg.connect(url, autocommit=True, connect_timeout=CONNECT_SECONDS,
                               prepare_threshold=None)
        _failed_at.pop(url, None)
        return conn
    except psycopg.OperationalError:
        _failed_at[url] = time.monotonic()
        raise
    finally:
        if failed_at is not None:
            _trying_again.release()


def _new_conn() -> psycopg.Connection:
    settings = get_settings()
    if settings.uses_sqlite:
        # Everything that reaches Postgres directly (accounts, OAuth state,
        # the embed worker, the Postgres migration runner) connects here; the memory
        # service itself goes through get_store() and runs on either store.
        raise ServerOnly("this is a Postgres feature (accounts, OAuth, "
                         "embeddings); DATABASE_URL names a SQLite file")
    extras.need("psycopg", extras.POSTGRES, "a Postgres store")
    from psycopg.rows import dict_row
    conn = _connect(settings.database_url)
    try:
        conn.row_factory = dict_row
        conn.cursor_factory = _counting_cursor()
        with conn.cursor() as cur:
            cur.execute("SET TIME ZONE 'UTC'")
            # The Postgres may be shared: a runaway query or a stuck transaction must never
            # hold a connection or lock for good and starve whatever else lives there.
            # SET does not accept bind parameters; values are ints from config (safe to inline).
            cur.execute(f"SET statement_timeout = {int(settings.statement_timeout_ms)}")
            cur.execute(f"SET idle_in_transaction_session_timeout = {int(settings.idle_tx_timeout_ms)}")
            cur.execute(f"SET lock_timeout = {int(settings.lock_timeout_ms)}")
    except BaseException:
        with contextlib.suppress(Exception):
            conn.close()
        raise
    return conn


def _conn_error_types() -> tuple[type[BaseException], ...]:
    psycopg = extras.need("psycopg", extras.POSTGRES, "a Postgres store")
    return (psycopg.OperationalError, psycopg.InterfaceError)


def _hung_up(conn: psycopg.Connection) -> bool:
    """Whether the database closed this idle connection, as it does when it restarts. It
    never speaks first to somebody who asked nothing, so anything to read is its goodbye."""
    try:
        return bool(select.select([conn], [], [], 0)[0])
    except (OSError, ValueError):  # closed on our side, or a number select cannot watch
        return conn.closed


def _get_conn() -> psycopg.Connection:
    conn = getattr(_local, "conn", None)
    if (conn is None or conn.closed or getattr(conn, "broken", False)
            or (not getattr(_local, "tx_depth", 0) and _hung_up(conn))):
        if conn is not None and not conn.closed:
            with contextlib.suppress(Exception):
                conn.close()
        conn = _new_conn()
        _local.conn = conn
        _local.rls_role_ready_for = None
    return conn


def close_pool() -> None:
    """Close this thread's connection (used to reset state, e.g. between tests)."""
    conn = getattr(_local, "conn", None)
    if conn is not None:
        with contextlib.suppress(Exception):
            conn.close()
        _local.conn = None
        _local.rls_role_ready_for = None
        _local.tx_depth = 0
        _local.tx_scope = None
        _local.tx_mode = None


@dataclass(frozen=True)
class Tenant:
    """A person acting in a workspace: what one transaction may see, and as whom."""

    user_id: str
    workspace_id: str


def tenant() -> Tenant | None:
    """The authenticated caller's person and workspace, or None when unscoped (a server
    without accounts, or the server's own work)."""
    caller = identity.current()
    if caller is None or not (caller.user_id or caller.workspace_id):
        return None
    try:
        return Tenant(str(UUID(caller.user_id)), str(UUID(caller.workspace_id)))
    except (ValueError, TypeError, AttributeError) as e:
        raise InvalidInput("a request needs both a valid person and a valid workspace") from e


def _can_set_rls_role(conn: psycopg.Connection, cur: psycopg.Cursor) -> bool:
    """Whether this connection may act as the restricted ``mayinsa_rls`` role. Only a yes is
    remembered (on this thread's connection): a role given meanwhile counts from the next call."""
    if getattr(_local, "rls_role_ready_for", None) is conn:
        return True
    cur.execute(
        "SELECT EXISTS ("
        "    SELECT 1 FROM pg_roles r "
        "    WHERE r.rolname = 'mayinsa_rls' AND pg_has_role(current_user, r.oid, 'MEMBER')"
        ") AS ok"
    )
    ok = bool(cur.fetchone()["ok"])
    if ok:
        _local.rls_role_ready_for = conn
    return ok


def _apply_rls(conn: psycopg.Connection, cur: psycopg.Cursor, who: Tenant) -> None:
    """Bind this transaction to a person in a workspace and drop to the restricted
    ``mayinsa_rls`` role.
    Fails closed rather than silently bypassing tenant RLS when the role is missing."""
    if not _can_set_rls_role(conn, cur):
        raise RuntimeError(
            "cannot enforce tenant RLS: role 'mayinsa_rls' is unavailable or not granted; "
            "run schema migrations before serving tenant requests"
        )
    cur.execute("SELECT set_config('app.user_id', %s, true), set_config('app.workspace_id', %s, true)",
                (who.user_id, who.workspace_id))
    cur.execute("SET LOCAL ROLE mayinsa_rls")


@contextlib.contextmanager
def _run_tx(
    scope: tuple[str, Tenant | None],
    *,
    mode: str = "rw",
    isolation_sql: str | None = None,
    rls: Tenant | None = None,
    autocommit_cursor: bool = False,
) -> Iterator[psycopg.Cursor]:
    """Open a Postgres transaction or cursor with stale-connection recovery and strict
    nested-scope/mode enforcement (inner savepoints cannot shed RLS or escalate read-only)."""
    depth = getattr(_local, "tx_depth", 0)
    outer_scope = getattr(_local, "tx_scope", None)
    outer_mode = getattr(_local, "tx_mode", None)
    if depth > 0:
        if outer_scope != scope:
            raise RuntimeError(
                f"conflicting nested database scope: active={outer_scope!r}, requested={scope!r}"
            )
        if mode == "rw" and outer_mode != "rw":
            raise RuntimeError(
                f"cannot start read-write transaction inside active {outer_mode!r} transaction"
            )
        if mode == "rr" and outer_mode != "rr":
            raise RuntimeError(
                f"cannot start REPEATABLE READ snapshot inside active {outer_mode!r} transaction"
            )

    conn_errors = _conn_error_types() if depth == 0 else ()
    attempts = 2 if depth == 0 else 1
    conn: psycopg.Connection | None = None
    tx_cm = None
    cur_cm = None
    cur: psycopg.Cursor | None = None
    for attempt in range(attempts):
        conn = _get_conn()
        tx_cm = None if autocommit_cursor else conn.transaction()
        cur_cm = conn.cursor()
        try:
            if tx_cm is not None:
                tx_cm.__enter__()
            cur = cur_cm.__enter__()
            if depth == 0:
                if isolation_sql is not None:
                    cur.execute(isolation_sql)
                if rls is not None:
                    _apply_rls(conn, cur, rls)
            break
        except BaseException as exc:
            with contextlib.suppress(Exception):
                if cur is not None:
                    cur_cm.__exit__(type(exc), exc, exc.__traceback__)
            with contextlib.suppress(Exception):
                if tx_cm is not None:
                    tx_cm.__exit__(type(exc), exc, exc.__traceback__)
            if conn.closed or getattr(conn, "broken", False) or isinstance(exc, conn_errors):
                if depth == 0:
                    close_pool()
                else:
                    # Outer savepoint frames are still unwinding; drop the broken socket
                    # without zeroing tx_depth/tx_scope out from under them.
                    with contextlib.suppress(Exception):
                        conn.close()
                    _local.conn = None
                    _local.rls_role_ready_for = None
            if attempt == 0 and isinstance(exc, conn_errors):
                continue
            raise

    assert conn is not None and cur is not None and cur_cm is not None
    _local.tx_depth = depth + 1
    if depth == 0:
        _local.tx_scope = scope
        _local.tx_mode = mode
    exc_info: tuple[Any, Any, Any] = (None, None, None)
    try:
        yield cur
    except BaseException as exc:
        exc_info = (type(exc), exc, exc.__traceback__)
        raise
    finally:
        _local.tx_depth = depth
        if depth == 0:
            _local.tx_scope = None
            _local.tx_mode = None
        try:
            with contextlib.suppress(Exception):
                cur_cm.__exit__(*exc_info)
            if tx_cm is not None:
                tx_cm.__exit__(*exc_info)
        finally:
            if conn.closed or getattr(conn, "broken", False):
                with contextlib.suppress(Exception):
                    conn.close()
                _local.conn = None
                _local.rls_role_ready_for = None


def _scope(who: Tenant | None) -> tuple[str, Tenant | None]:
    return ("rls", who) if who is not None else ("unscoped", None)


@contextlib.contextmanager
def tx() -> Iterator[psycopg.Cursor]:
    """Run inside an explicit transaction; commit on success, roll back on error."""
    who = tenant()
    with _run_tx(_scope(who), mode="rw", rls=who) as cur:
        yield cur


@contextlib.contextmanager
def snapshot() -> Iterator[psycopg.Cursor]:
    """A read-only transaction in which every statement sees the same committed state
    (REPEATABLE READ): a read across several tables that a concurrent write must not
    tear. Kept short: the caller reads, then leaves."""
    who = tenant()
    with _run_tx(
        _scope(who),
        mode="rr",
        isolation_sql="SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY",
        rls=who,
    ) as cur:
        yield cur


@contextlib.contextmanager
def cursor() -> Iterator[psycopg.Cursor]:
    """A read cursor: transaction-scoped under RLS when a tenant caller is active,
    otherwise autocommit so each read commits immediately."""
    who = tenant()
    if who is not None:
        with _run_tx(_scope(who), mode="ro", isolation_sql="SET TRANSACTION READ ONLY", rls=who) as cur:
            yield cur
    else:
        with _run_tx(_scope(None), mode="ro", autocommit_cursor=True) as cur:
            yield cur


@contextlib.contextmanager
def system_tx() -> Iterator[psycopg.Cursor]:
    """Explicit transaction without tenant RLS switching (auth/OAuth/migration internals)."""
    with _run_tx(("system", None), mode="rw") as cur:
        yield cur


def narrow(cur: psycopg.Cursor, who: Tenant) -> None:
    """From here on this transaction of the server's own sees and does only what the person
    may in their workspace."""
    _apply_rls(cur.connection, cur, who)


@contextlib.contextmanager
def system_cursor() -> Iterator[psycopg.Cursor]:
    """Autocommit cursor without tenant RLS switching (auth/OAuth/migration internals)."""
    with _run_tx(("system", None), mode="ro", autocommit_cursor=True) as cur:
        yield cur


def fetch_all(sql: str, params: dict[str, Any] | tuple[Any, ...] | None = None) -> list[dict]:
    with cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def fetch_one(sql: str, params: dict[str, Any] | tuple[Any, ...] | None = None) -> dict | None:
    with cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchone()
