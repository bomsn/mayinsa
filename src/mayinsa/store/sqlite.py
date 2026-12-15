"""The SQLite store: one local file, zero setup, the same protocol as Postgres.

Decisions stay in the core; this only reads and writes, so a pack, a list or a write
result comes out the same on either store. What Postgres does in the database and
SQLite cannot, Python does here, identically:

  - Writers are serialized. Every write transaction starts with ``BEGIN IMMEDIATE``,
    which takes the database's single write lock, so a read-decide-write never
    interleaves with another writer (any process); ``FOR UPDATE`` has nothing left to do.
    The live-uniqueness indexes are kept anyway, and their violations, like a busy
    lock, are retryable.
  - Every time is the store's: UTC ISO-8601 text with microseconds, written from Python,
    so text order is time order and a cursor keyed on a time round-trips exactly. A write
    transaction reads the clock once, after it holds the lock, and stamps every row with
    it (Postgres' ``now()`` is likewise its transaction's start).
  - Item numbers, and the item a version continues, come from the store, not from
    triggers (Postgres' 0010 triggers exist for older builds writing the same database;
    nothing but this build writes a SQLite file).
  - Similarity is ``core/trigram.py`` registered as ``similarity()``, so a prefilter
    admits exactly what pg_trgm's ``%`` (0.3) admits; full-text matching is FTS5,
    ranked as Postgres' ts_rank_cd ranks (matched words, the body at half weight).
    FTS queries are built from the user's words in Python, so no text can reach FTS5's
    query syntax.

JSON values are stored in jsonb's key order (shorter keys first), so a dict read back
iterates as it does from Postgres and rendered text is the same on both stores.
"""

from __future__ import annotations

import contextlib
import json
import math
import re
import sqlite3
import threading
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path, PurePath
from typing import Any
from urllib.parse import quote

from ..config import SQLITE_URL_PREFIX, Settings
from ..core import trigram
from ..core.errors import Conflict, SchemaTooNew, ServerOnly
from .base import ItemScope, Row, ScoredId
from .sql import (
    HISTORY_VISIBLE,
    LINK_COLUMNS,
    NICHE_COLUMNS,
    PROJECT_COLUMNS,
    PROVENANCE,
    TYPE_COLUMNS,
    VERSION_COLUMNS,
    keyset_after,
    query_words,
)

URL_PREFIX = SQLITE_URL_PREFIX
MIN_VERSION = (3, 35, 0)  # RETURNING

_TIME_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"

# Columns (and aliases) whose values are times, JSON, or booleans. SQLite returns text
# and integers; the protocol promises what Postgres returns.
_TIMES = frozenset({
    "created_at", "updated_at", "archived_at", "valid_from", "valid_to", "recorded_at",
    "expired_at", "last_touched_at", "last_surfaced_at", "applied_at", "at", "saved_at",
    "touched_at", "claimed_at", "heartbeat_at", "lease_expires_at", "expires_at", "acked_at",
})
# (Not "detail": fg_audit_log's is JSON the store only writes, fg_deploy_migrations' is
# text. Read an audit detail with json_text(detail, 'key').)
_JSON = frozenset({"metadata", "fields", "content_schema", "subject_keys"})
_BOOLS = frozenset({"live", "from_live", "to_live", "is_active"})

_MEMORY_COLUMNS = ("project_id", "niche_id", "type_id", "subject", "content", "metadata",
                   "dedup_hash", "external_id", "source", "created_by",
                   "body", "fields", "status", "origin", "client", "agent")

# pg_trgm's similarity_threshold: what `content % q` admits.
_TRGM_PREFILTER = 0.3


_W_TRGM = 0.5
_W_FTS = 0.5

# Postgres ranks terms with ts_rank_cd(tsv, q, 32) on an unweighted tsvector: 0.1 for
# every word the any-term query matched, normalized r / (r + 1) (one match 0.0909, two
# 0.1667, three 0.2308, however long the text). FTS5's highlight() marks every token the
# query matched, stemmed as it was indexed, so counting its marks counts the same
# matches. (FTS5's bm25 weighs each term by its rarity in the whole file instead: on a
# small store every term scores about zero.)
_LEXEME_WEIGHT = 0.1


def _marks(text: str) -> str:
    return f"(length({text}) - length(replace({text}, char(1), '')))"


def _term_hits(with_body: bool, scope: str) -> str:
    """CTEs ending in ``hits(seq, ns, nb)``: for each version in ``scope`` (a condition
    on ``m``) that the MATCH (:terms) found, how many words it matched in the summary
    and in the body (a mark the text itself held is not a match). Only rows in scope
    are highlighted, and each once (materialized): highlight() re-reads its row."""
    body = ("highlight(fg_memories_fts, 1, char(1), char(2)) AS hb, fg_memories_fts.body"
            if with_body else "NULL AS hb, NULL AS body")
    return f"""
        marked AS MATERIALIZED (
            SELECT fg_memories_fts.rowid AS seq,
                   highlight(fg_memories_fts, 0, char(1), char(2)) AS hs,
                   fg_memories_fts.summary AS summary, {body}
            FROM fg_memories_fts CROSS JOIN fg_memories m ON m.seq = fg_memories_fts.rowid
            WHERE fg_memories_fts MATCH :terms AND {scope}),
        hits AS MATERIALIZED (
            SELECT seq, {_marks('hs')} - {_marks('summary')} AS ns,
                   coalesce({_marks('hb')} - {_marks('body')}, 0) AS nb
            FROM marked)"""


_NO_HITS = "hits AS (SELECT NULL AS seq, NULL AS ns, NULL AS nb WHERE 0)"


def _rank(hits: str) -> str:
    """ts_rank_cd's rank for that many matched words (0 when the row matched none)."""
    return f"coalesce(({_LEXEME_WEIGHT} * {hits}) / ({_LEXEME_WEIGHT} * {hits} + 1.0), 0)"

# Postgres' english stop list (tsearch_data/english.stop): to_tsvector('english') drops
# these, so a query made only of them has no terms, and a term-match never rests on one.
STOPWORDS = frozenset(
    "i me my myself we our ours ourselves you your yours yourself yourselves he him his "
    "himself she her hers herself it its itself they them their theirs themselves what "
    "which who whom this that these those am is are was were be been being have has had "
    "having do does did doing a an the and but if or because as until while of at by for "
    "with about against between into through during before after above below to from up "
    "down in out on off over under again further then once here there when where why how "
    "all any both each few more most other some such no nor not only own same so than too "
    "very s t can will just don should now".split())
_TERM = re.compile(r"[^\W_]+")

# Only rules in force pin (as in Postgres).
_IN_FORCE = "coalesce(m.status, 'active') = 'active'"

_ITEM_SELECT = f"""
    m.id AS id, m.item_no, t.slug AS type, t.kind, m.status, m.content, m.fields,
    n.slug AS niche, m.expired_at IS NULL AS live,
    max(m.recorded_at, coalesce(m.last_touched_at, m.recorded_at)) AS touched_at,
    {PROVENANCE}
"""
_ITEM_FROM = ("fg_memories m JOIN fg_types t ON t.id = m.type_id "
              "LEFT JOIN fg_niches n ON n.id = m.niche_id")


def path_of(url: str) -> str | None:
    """The file a ``sqlite:///<path>`` URL names, else None (not a SQLite URL)."""
    if not url.startswith(URL_PREFIX):
        return None
    path = url[len(URL_PREFIX):]
    if not path or path == ":memory:" or path.startswith("file:"):
        # Every thread and process must open the same database: an in-memory one is
        # private to one connection.
        raise ValueError(f"{url!r} does not name a database file")
    return path


# --------------------------------------------------------------------------- values


def utcnow() -> datetime:
    return datetime.now(UTC)


def to_text(dt: datetime) -> str:
    if dt.tzinfo is None:  # naive means UTC, as render.day reads it
        dt = dt.replace(tzinfo=UTC)
    u = dt.astimezone(UTC)
    # Explicit 4-digit year: glibc strftime('%Y') omits leading zeros for years < 1000,
    # which breaks SQLite's lexicographic timestamp comparisons on Linux.
    return (f"{u.year:04d}-{u.month:02d}-{u.day:02d}T"
            f"{u.hour:02d}:{u.minute:02d}:{u.second:02d}.{u.microsecond:06d}Z")


def from_text(value: str) -> datetime:
    # fromisoformat reads the store's format (the 'Z' since Python 3.11) in C; a listing
    # converts thousands of times, and strptime was most of a page's cost.
    return datetime.fromisoformat(value).astimezone(UTC)


def _jsonb_number(value: float) -> str:
    """A float as jsonb prints it, which is as a numeric: in plain digits, with the scale
    of the text it was written as (Python's shortest repr, which is what Postgres parses)
    and no sign on zero. So ``1e+16`` is ``10000000000000000`` (read back as an int, as
    from Postgres), ``1e-07`` is ``0.0000001`` and ``-0.0`` is ``0.0``."""
    if not math.isfinite(value):
        raise ValueError(f"{value!r} is not a JSON number")  # refused before any write
    number = Decimal(repr(value))
    if number == 0:
        scale = max(0, -number.as_tuple().exponent)
        return "0." + "0" * scale if scale else "0"
    return format(number, "f")


def _jsonb_key(key: Any) -> str:
    if isinstance(key, str):
        return key
    if isinstance(key, bool) or key is None:  # as json.dumps turns them into keys
        return {True: "true", False: "false", None: "null"}[key]
    if isinstance(key, (int, float)):
        return str(key) if isinstance(key, int) else repr(key)
    raise TypeError(f"a JSON key must be text, not {type(key).__name__}")


def _jsonb_text(value: Any, out: list[str]) -> None:
    if value is None:
        out.append("null")
    elif value is True or value is False:
        out.append("true" if value else "false")
    elif isinstance(value, str):
        out.append(json.dumps(value, ensure_ascii=False))
    elif isinstance(value, int):
        out.append(str(int(value)))
    elif isinstance(value, float):
        out.append(_jsonb_number(value))
    elif isinstance(value, dict):
        # jsonb's storage order: shorter keys first, then bytewise
        items = sorted(((_jsonb_key(k), v) for k, v in value.items()),
                       key=lambda kv: (len(kv[0].encode()), kv[0].encode()))
        out.append("{")
        for i, (k, v) in enumerate(items):
            out.append(("" if i == 0 else ", ") + json.dumps(k, ensure_ascii=False) + ": ")
            _jsonb_text(v, out)
        out.append("}")
    elif isinstance(value, (list, tuple)):
        out.append("[")
        for i, v in enumerate(value):
            if i:
                out.append(", ")
            _jsonb_text(v, out)
        out.append("]")
    else:
        raise TypeError(f"{type(value).__name__} is not a JSON value")


def to_json(value: Any) -> str:
    """A JSON value as Postgres' jsonb hands it back as text (the key order and number
    spelling above), so the same write reads back the same from either store."""
    out: list[str] = []
    _jsonb_text(value, out)
    return "".join(out)


def _param(value: Any) -> Any:
    if isinstance(value, datetime):
        return to_text(value)
    if isinstance(value, (dict, list, tuple)):
        return to_json(list(value) if isinstance(value, tuple) else value)
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    return value


def _restore_value(column: str, value: Any) -> Any:
    # metadata and fields as _insert writes them (to_json: a None would be the JSON null,
    # where params() binds SQL NULL); params() adapts the rest.
    return to_json(value) if column in ("metadata", "fields") else value


def params(values: dict[str, Any]) -> dict[str, Any]:
    """Named parameters as SQLite binds them: times as store text, lists and dicts as
    JSON (a list is read with ``json_each``)."""
    return {k: _param(v) for k, v in values.items()}


def _convert(name: str, value: Any) -> Any:
    if value is None:
        return None
    if name in _TIMES:
        return from_text(value)
    if name in _JSON:
        return json.loads(value)
    if name in _BOOLS:
        return bool(value)
    return value


def _row_factory(cur: sqlite3.Cursor, row: tuple) -> Row:
    return {d[0]: _convert(d[0], v) for d, v in zip(cur.description, row)}


def json_text(document: str | None, key: str) -> str | None:
    """Postgres' ``document->>key``: a string as itself, any other value as JSON text,
    a missing key or null as NULL."""
    if document is None:
        return None
    value = json.loads(document).get(key)
    if value is None or isinstance(value, str):
        return value
    return to_json(value)


def fts_query(text: str, column: str | None = None) -> str | None:
    """An FTS5 query matching any of the query's words, as Postgres' any-term tsquery
    does (pg_text.ANY_TERM_QUERY over the same ``query_words``); None when nothing is
    left. A word joined by punctuation (``platform_source_shifts``) is one phrase of its
    parts, as Postgres' parser makes it; a lone stop word is dropped, as Postgres drops
    it. Every alternative is a quoted string of word characters, so nothing the user
    typed is read as FTS5 syntax."""
    alternatives = []
    for word in query_words(text):
        tokens = _TERM.findall(word.lower())
        if tokens and not all(t in STOPWORDS for t in tokens):
            alternatives.append('"' + " ".join(tokens) + '"')
    if not alternatives:
        return None
    expr = " OR ".join(dict.fromkeys(alternatives))
    return f"{column} : ({expr})" if column else expr


# --------------------------------------------------------------------------- connections

_local = threading.local()
_checked: set[str] = set()
_check_lock = threading.Lock()


def _require_features(conn: sqlite3.Connection) -> None:
    if sqlite3.sqlite_version_info < MIN_VERSION:
        raise RuntimeError(
            f"SQLite {sqlite3.sqlite_version} is too old: the local store needs "
            f"{'.'.join(map(str, MIN_VERSION))} or newer (RETURNING)")
    try:
        conn.execute("SELECT json_extract('{\"a\": 1}', '$.a')").fetchone()
    except sqlite3.OperationalError as e:
        # only a missing function means no JSON support; anything else (the first read
        # of a file can fail as read-only, rolling back a hot journal) is said as itself
        if "no such function" in str(e).lower():
            raise RuntimeError("this SQLite build has no JSON functions") from e
        raise
    try:
        conn.execute("CREATE VIRTUAL TABLE temp.fg_fts5_probe USING fts5(x)")
        conn.execute("DROP TABLE temp.fg_fts5_probe")
    except sqlite3.OperationalError as e:
        # only a missing module means no FTS5; anything else (a read-only file or folder)
        # is that problem, said as itself
        if "no such module" in str(e).lower():
            raise RuntimeError("this SQLite build has no FTS5 (full-text search)") from e
        raise


def read_only_uri(path: PurePath) -> str:
    """A ``mode=ro`` SQLite URI for a file, a network share's included (``Path.as_uri``
    gives ``file://nas/share/...``, whose authority SQLite refuses; SQLite reads a share
    as ``file:////nas/share/...``). A read through it never writes the file: ``connect``
    sets WAL mode, which writes a header into an empty file."""
    if isinstance(path, Path):
        path = path.resolve()
    text = path.as_posix()
    if not text.startswith("/"):  # a drive letter: file:///C:/...
        text = "/" + text
    return "file://" + quote(text, safe="/:") + "?mode=ro"


def connect(path: str, settings: Settings) -> sqlite3.Connection:
    """A connection with the store's settings: WAL, foreign keys, a busy wait as long as
    the server's lock timeout, dict rows, and the functions the store's SQL calls."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=True,
                           timeout=settings.lock_timeout_ms / 1000)
    conn.row_factory = _row_factory
    with _check_lock:
        if path not in _checked:
            _require_features(conn)
            # WAL lets readers run beside the writer; it is a property of the file.
            conn.execute("PRAGMA journal_mode = WAL")
            _checked.add(path)
    conn.execute("PRAGMA foreign_keys = ON")
    # FULL: a commit is on disk when it returns, as Postgres' is (NORMAL can lose the last
    # commits on a power cut, and a memory store's writes are the user's words).
    conn.execute("PRAGMA synchronous = FULL")
    conn.execute(f"PRAGMA busy_timeout = {int(settings.lock_timeout_ms)}")
    conn.create_function("similarity", 2, _similarity, deterministic=True)
    conn.create_function("json_text", 2, json_text, deterministic=True)
    return conn


def _similarity(a: str | None, b: str | None) -> float:
    return trigram.similarity(a or "", b or "")


def _connection(path: str, settings: Settings) -> sqlite3.Connection:
    conns: dict[str, sqlite3.Connection] = getattr(_local, "conns", None) or {}
    _local.conns = conns
    conn = conns.get(path)
    if conn is None:
        conn = conns[path] = connect(path, settings)
    return conn


_shipped: list[int] = []


def _newer_level(conn: sqlite3.Connection) -> int | None:
    """The file's schema level when a newer release migrated it, else None. A start
    refuses such a file (``check_schema_compatible``); this is the same check for a
    session that was already running when another client upgraded the shared file."""
    if not _shipped:
        from ..migrate_sqlite import shipped_level  # it imports this module

        _shipped.append(shipped_level())
    level = conn.execute("PRAGMA user_version").fetchone()["user_version"]
    return level if level > _shipped[0] else None


def _check_level(conn: sqlite3.Connection) -> None:
    level = _newer_level(conn)
    if level is not None:
        raise SchemaTooNew(
            f"the memory file is at schema level {level}, past the {_shipped[0]} this client "
            "knows: a newer release upgraded it while this one ran. Upgrade this client and "
            "restart it; nothing was read or written.")


def close_connections() -> None:
    """Close this thread's connections (to reset state, e.g. between tests)."""
    for conn in (getattr(_local, "conns", None) or {}).values():
        with contextlib.suppress(Exception):
            conn.close()
    _local.conns = {}


def _niche_clause(niche_ids: list[str]) -> str:
    if niche_ids:
        return ("AND (m.niche_id IN (SELECT value FROM json_each(:niche_ids)) "
                "OR m.niche_id IS NULL)")
    return "AND m.niche_id IS NULL"


# --------------------------------------------------------------------------- reads


class SqliteRead:
    """One read on the thread's connection. Outside a write, each statement is its own
    read transaction (as Postgres' autocommit reads)."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def _one(self, sql: str, values: dict[str, Any] | None = None) -> Row | None:
        # Closed at once: a statement left mid-result keeps its read snapshot, and later
        # reads on this connection would see the database as it was then.
        cur = self.conn.execute(sql, params(values or {}))
        try:
            return cur.fetchone()
        finally:
            cur.close()

    def _all(self, sql: str, values: dict[str, Any] | None = None) -> list[Row]:
        return self.conn.execute(sql, params(values or {})).fetchall()

    def _close(self, query: str) -> tuple[str, dict[str, Any]]:
        """A CTE ``close(seq)``: every version whose content can reach similarity 0.3
        with ``query`` (more may come; the caller scores them with the same Python the
        core scores with, so none that can't qualify survives).

        similarity = c / (a + b - c) for c shared trigrams, a in the query and b in the
        row; with b >= c, reaching 0.3 needs c >= 0.3 a, i.e. c >= k = ceil(3a / 10). A
        row sharing k of the query's trigrams shares at least one of any a - k + 1 of
        them, whichever k - 1 are left out. Leaving out the most common (by
        fg_trigram_counts) reads the shortest posting lists; which ones are left out
        changes the cost, never the rows found."""
        grams = sorted(trigram.trigrams(query))
        a = len(grams)
        keep = a - (3 * a + 9) // 10 + 1 if a else 0
        counts = {r["trigram"]: r["n"] for r in self._all(
            "SELECT trigram, n FROM fg_trigram_counts "
            "WHERE trigram IN (SELECT value FROM json_each(:g))", {"g": grams})}
        rarest = sorted(grams, key=lambda g: (counts.get(g, 0), g))[:keep]
        sql = """close AS MATERIALIZED (
            SELECT DISTINCT seq FROM fg_memory_trigrams
            WHERE trigram IN (SELECT value FROM json_each(:qrare)))"""
        return sql, {"qrare": rarest}

    # ---- taxonomy ----------------------------------------------------------
    def project(self, slug: str) -> Row | None:
        return self._one("SELECT * FROM fg_projects WHERE slug = :slug", {"slug": slug})

    def projects_with_counts(self) -> list[Row]:
        return self._all(
            """
            SELECT p.slug, p.title, p.description,
                   count(m.id) FILTER (WHERE m.expired_at IS NULL) AS memories
            FROM fg_projects p
            LEFT JOIN fg_memories m ON m.project_id = p.id
            WHERE p.archived_at IS NULL
            GROUP BY p.id
            ORDER BY p.slug
            """
        )

    def count_projects(self, *, exclude_slug: str = "global") -> int:
        row = self._one(
            "SELECT count(*) AS n FROM fg_projects WHERE archived_at IS NULL AND slug <> :s",
            {"s": exclude_slug},
        )
        return int(row["n"])

    def count_live_memories(self) -> int:
        row = self._one(
            "SELECT count(*) AS n FROM fg_memories m "
            "JOIN fg_projects p ON p.id = m.project_id "
            "WHERE m.expired_at IS NULL AND p.archived_at IS NULL"
        )
        return int(row["n"])

    def niche(self, project_id: str, path: str) -> Row | None:
        return self._one("SELECT * FROM fg_niches WHERE project_id = :p AND slug = :s",
                         {"p": project_id, "s": path})

    def niche_slugs(self, project_id: str) -> list[str]:
        rows = self._all("SELECT slug FROM fg_niches WHERE project_id = :p "
                         "AND archived_at IS NULL", {"p": project_id})
        return [r["slug"] for r in rows]

    def niche_ids(self, project_id: str, paths: list[str]) -> list[str]:
        rows = self._all("SELECT id FROM fg_niches WHERE project_id = :p "
                         "AND slug IN (SELECT value FROM json_each(:paths))",
                         {"p": project_id, "paths": paths})
        return [r["id"] for r in rows]

    def niche_children(self, project_id: str, parent: str | None, limit: int) -> list[Row]:
        if parent is None:
            return self._all(
                """
                SELECT n.slug, count(m.id) FILTER (WHERE m.expired_at IS NULL) AS memories
                FROM fg_niches n LEFT JOIN fg_memories m ON m.niche_id = n.id
                WHERE n.project_id = :p AND n.archived_at IS NULL AND n.slug NOT LIKE '%/%'
                GROUP BY n.id ORDER BY memories DESC, n.slug LIMIT :limit
                """,
                {"p": project_id, "limit": limit},
            )
        return self._all(
            """
            SELECT n.slug, count(m.id) FILTER (WHERE m.expired_at IS NULL) AS memories
            FROM fg_niches n LEFT JOIN fg_memories m ON m.niche_id = n.id
            WHERE n.project_id = :p AND n.archived_at IS NULL
              AND n.slug LIKE :under AND n.slug NOT LIKE :deeper
            GROUP BY n.id ORDER BY memories DESC, n.slug LIMIT :limit
            """,
            {"p": project_id, "under": parent + "/%", "deeper": parent + "/%/%",
             "limit": limit},
        )

    def niches_with_counts(self, project_id: str) -> list[Row]:
        return self._all(
            """
            SELECT n.slug, n.title, n.description,
                   count(m.id) FILTER (WHERE m.expired_at IS NULL) AS memories
            FROM fg_niches n
            LEFT JOIN fg_memories m ON m.niche_id = n.id
            WHERE n.project_id = :p AND n.archived_at IS NULL
            GROUP BY n.id
            ORDER BY n.slug
            """,
            {"p": project_id},
        )

    def type(self, project_id: str, slug: str) -> Row | None:
        return self._one("SELECT * FROM fg_types WHERE project_id = :p AND slug = :s",
                         {"p": project_id, "s": slug})

    def type_by_id(self, type_id: str) -> Row | None:
        return self._one("SELECT * FROM fg_types WHERE id = :id", {"id": type_id})

    def type_ids(self, project_id: str, *, policy: str | None = None,
                 slug: str | None = None, include_archived: bool = False) -> list[str]:
        sql = "SELECT id FROM fg_types WHERE project_id = :p"
        if policy:
            sql += " AND surfacing_policy = :policy"
        if not include_archived:
            sql += " AND archived_at IS NULL"
        if slug is not None:
            sql += " AND slug = :slug"
        return [r["id"] for r in self._all(sql, {"p": project_id, "policy": policy,
                                                  "slug": slug})]

    def digest_types(self, project_id: str, slug: str | None) -> list[Row]:
        return self._all(
            "SELECT id, slug, digest_n FROM fg_types WHERE project_id = :p "
            "AND surfacing_policy = 'digest' AND archived_at IS NULL "
            + ("AND slug = :slug " if slug else "")
            + "ORDER BY priority DESC, slug, id",
            {"p": project_id, "slug": slug},
        )

    def types_with_counts(self, project_id: str) -> list[Row]:
        return self._all(
            """
            SELECT t.slug, t.title, t.description, t.kind, t.surfacing_policy, t.merge_mode,
                   t.priority, t.digest_n, t.char_limit, t.subject_keys,
                   count(m.id) FILTER (WHERE m.expired_at IS NULL) AS count
            FROM fg_types t
            LEFT JOIN fg_memories m ON m.type_id = t.id
            WHERE t.project_id = :p AND t.archived_at IS NULL
            GROUP BY t.id
            ORDER BY t.priority DESC, t.slug
            """,
            {"p": project_id},
        )

    # ---- memory lookups ------------------------------------------------------
    def live_id_by_hash(self, dedup_hash: bytes, *, exclude_id: str | None = None) -> str | None:
        row = self._one(
            "SELECT id FROM fg_memories WHERE dedup_hash = :h AND expired_at IS NULL"
            + (" AND id <> :x" if exclude_id else ""), {"h": dedup_hash, "x": exclude_id})
        return row["id"] if row else None

    def live_id_by_external_id(self, project_id: str, type_id: str, external_id: str) -> str | None:
        row = self._one(
            "SELECT id FROM fg_memories WHERE project_id = :p AND type_id = :t "
            "AND external_id = :e AND expired_at IS NULL",
            {"p": project_id, "t": type_id, "e": external_id})
        return row["id"] if row else None

    def live_id_by_subject(self, type_id: str, subject: str, *,
                           exclude_id: str | None = None) -> str | None:
        row = self._one(
            "SELECT id FROM fg_memories WHERE type_id = :t AND subject = :s "
            "AND expired_at IS NULL" + (" AND id <> :x" if exclude_id else ""),
            {"t": type_id, "s": subject, "x": exclude_id})
        return row["id"] if row else None

    def near_dup_candidates(self, project_id: str, type_id: str, niche_id: str | None,
                            content: str, limit: int) -> list[Row]:
        # The same prefilter pg_trgm's `%` applies (similarity >= 0.3), computed by the
        # same Python the core re-scores with.
        close, qparams = self._close(content)
        return self._all(
            f"""
            WITH {close}
            SELECT id, content, metadata FROM (
                SELECT m.id, m.content, m.metadata, m.recorded_at,
                       similarity(m.content, :q) AS sim
                FROM close c JOIN fg_memories m ON m.seq = c.seq
                WHERE m.project_id = :p AND m.type_id = :t AND m.niche_id IS :n
                  AND m.expired_at IS NULL AND m.tier = 'active')
            WHERE sim >= {_TRGM_PREFILTER}
            ORDER BY sim DESC, recorded_at, id
            LIMIT :limit
            """,
            {"q": content, "p": project_id, "t": type_id, "n": niche_id, "limit": limit,
             **qparams},
        )

    # ---- items ------------------------------------------------------------------
    def version(self, memory_id: str) -> Row | None:
        return self._one("SELECT id, project_id, item_no, expired_at IS NULL AS live "
                         "FROM fg_memories WHERE id = :id", {"id": memory_id})

    def item_head(self, project_id: str, item_no: int) -> Row | None:
        return self._one(f"SELECT {_MEMORY_ROW} FROM fg_memories WHERE project_id = :p "
                         "AND item_no = :n AND expired_at IS NULL",
                         {"p": project_id, "n": item_no})

    def item_heads(self, project_id: str, item_nos: list[int]) -> dict[int, Row]:
        if not item_nos:
            return {}
        rows = self._all(
            f"SELECT {_MEMORY_ROW} FROM fg_memories WHERE project_id = :p "
            "AND item_no IN (SELECT value FROM json_each(:ns)) AND expired_at IS NULL",
            {"p": project_id, "ns": item_nos},
        )
        return {r["item_no"]: r for r in rows}

    def proposal_counts(self, since: datetime | None, *,
                        project_id: str | None = None) -> tuple[int, int]:
        where = ["p.archived_at IS NULL", "t.archived_at IS NULL", "t.kind = 'rule'",
                 "m.status = 'proposed'", "m.expired_at IS NULL", "m.tier = 'active'"]
        values: dict[str, Any] = {}
        if project_id is not None:
            where.append("m.project_id = :p")
            values["p"] = project_id
        if since is None:
            recent_expr = "count(*)"
        else:
            recent_expr = "coalesce(sum(CASE WHEN m.recorded_at >= :since THEN 1 ELSE 0 END), 0)"
            values["since"] = since
        row = self._one(
            f"SELECT count(*) AS total, {recent_expr} AS recent "
            "FROM fg_memories m JOIN fg_types t ON t.id = m.type_id "
            "JOIN fg_projects p ON p.id = m.project_id "
            f"WHERE {' AND '.join(where)}",
            values,
        )
        return int(row["total"]), int(row["recent"])

    def link_target(self, project_id: str, item_no: int, kind: str) -> int | None:
        row = self._one(
            "SELECT to_item FROM fg_links WHERE project_id = :p AND from_item = :n "
            "AND kind = :k ORDER BY created_at DESC, to_item LIMIT 1",
            {"p": project_id, "n": item_no, "k": kind})
        return row["to_item"] if row else None

    def similar_candidates(self, project_id: str, type_id: str, content: str,
                           limit: int) -> list[Row]:
        close, qparams = self._close(content)
        return self._all(
            f"""
            WITH {close}
            SELECT id, item_no, content, niche_id, origin, client, agent, saved_at, body_chars FROM (
                SELECT m.id, m.item_no, m.content, m.niche_id, {PROVENANCE},
                       m.recorded_at, similarity(m.content, :q) AS sim
                FROM close c JOIN fg_memories m ON m.seq = c.seq
                WHERE m.project_id = :p AND m.type_id = :t
                  AND m.expired_at IS NULL AND m.tier = 'active')
            WHERE sim >= {_TRGM_PREFILTER}
            ORDER BY sim DESC, recorded_at, id
            LIMIT :limit
            """,
            {"q": content, "p": project_id, "t": type_id, "limit": limit, **qparams},
        )

    # ---- complete reads ---------------------------------------------------------
    def now(self) -> datetime:
        return utcnow()

    def listing_start(self) -> datetime:
        # A row's time is its writer's, read once the writer holds the write lock. Taking
        # that lock here (and letting it go at once) waits out any write in flight, so
        # every write that can still commit stamps its rows at or after this moment.
        if self.conn.in_transaction:  # inside a write: no other writer can be in flight
            return utcnow()
        try:
            self.conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as e:
            if not _retryable(e):
                raise
            raise Conflict("a write is holding the store longer than the busy timeout "
                           "(LOCK_TIMEOUT_MS); the listing can't start until it ends. "
                           "Try again.") from e
        try:
            return utcnow()
        finally:
            self.conn.execute("ROLLBACK")

    def project_by_id(self, project_id: str) -> Row | None:
        return self._one("SELECT * FROM fg_projects WHERE id = :id", {"id": project_id})

    def type_rows(self, project_id: str) -> list[Row]:
        return self._all("SELECT * FROM fg_types WHERE project_id = :p ORDER BY slug",
                         {"p": project_id})

    def niche_subtree_ids(self, project_id: str, path: str) -> list[str]:
        # slugify_path() turns '%' and '_' into '-', so the LIKE pattern is literal.
        rows = self._all("SELECT id FROM fg_niches WHERE project_id = :p "
                         "AND (slug = :path OR slug LIKE :under) ORDER BY slug",
                         {"p": project_id, "path": path, "under": path + "/%"})
        return [r["id"] for r in rows]

    # ---- listings (keyset pages; core/items.py decides the order) ----------------
    def _scope(self, scope: ItemScope) -> tuple[str, dict]:
        where = ["m.project_id = :p", "m.type_id IN (SELECT value FROM json_each(:types))",
                 "m.expired_at IS NULL", "m.tier = 'active'"]
        values: dict[str, Any] = {"p": scope.project_id, "types": scope.type_ids}
        if scope.root_only:
            where.append("m.niche_id IS NULL")
        elif scope.niche_ids is not None:
            where.append("m.niche_id IN (SELECT value FROM json_each(:niches))")
            values["niches"] = scope.niche_ids
        if scope.statuses is not None:
            where.append("m.status IN (SELECT value FROM json_each(:statuses))")
            values["statuses"] = scope.statuses
        if scope.not_statuses:
            where.append("(m.status IS NULL OR m.status NOT IN "
                         "(SELECT value FROM json_each(:not_statuses)))")
            values["not_statuses"] = scope.not_statuses
        if scope.agent is not None:
            where.append("m.agent = :agent")
            values["agent"] = scope.agent
        if scope.since is not None:
            where.append("m.recorded_at >= :since")
            values["since"] = scope.since
        if scope.board_stage is not None or scope.claimed_by is not None:
            bwhere = ["b.project_id = m.project_id", "b.item_no = m.item_no"]
            if scope.board_stage == "active":
                bwhere.append("(b.stage IN ('in_progress', 'blocked') OR b.holder IS NOT NULL)")
            elif scope.board_stage is not None:
                bwhere.append("b.stage = :board_stage")
                values["board_stage"] = scope.board_stage
            if scope.claimed_by == "stale":
                bwhere.append("b.holder IS NOT NULL AND b.lease_expires_at <= :stale_at")
                values["stale_at"] = scope.stale_at
            elif scope.claimed_by == "any":
                bwhere.append("b.holder IS NOT NULL")
            elif scope.claimed_by is not None:
                bwhere.append("b.holder = :claimed_by")
                values["claimed_by"] = scope.claimed_by
            where.append(f"EXISTS (SELECT 1 FROM fg_board b WHERE {' AND '.join(bwhere)})")
        return " AND ".join(where), values

    def _score(self, field: str | None) -> str:
        """As the Postgres store's (kinds.roi in SQL), in SQLite's JSON functions."""
        if field is None:
            ints = " AND ".join(f"json_type(m.fields, '$.{f}') = 'integer'"
                                for f in ("impact", "effort", "confidence"))
            return (f"CASE WHEN {ints} THEN CASE WHEN json_extract(m.fields, '$.effort') > 0 "
                    "THEN json_extract(m.fields, '$.impact') * "
                    "json_extract(m.fields, '$.confidence') * 1.0 "
                    "/ json_extract(m.fields, '$.effort') END END")
        # by key through json_each: a declared field's name is any text, which a JSON
        # path can't always spell; as a float, as Postgres (float8) and the cursor compare
        return ("(SELECT CASE WHEN f.type IN ('integer', 'real') THEN CAST(f.value AS REAL) END "
                "FROM json_each(m.fields) f WHERE f.key = :field)")

    def _order_expr(self, name: str, field: str | None) -> str:
        return {"item_no": "m.item_no",
                "touched": "max(m.recorded_at, coalesce(m.last_touched_at, m.recorded_at))",
                "saved": "m.recorded_at",
                "unscored": f"(CASE WHEN ({self._score(field)}) IS NULL THEN 1 ELSE 0 END)",
                "score": f"coalesce(({self._score(field)}), 0)",
                "group_type": "t.slug COLLATE BINARY", "group_kind": "t.kind COLLATE BINARY",
                "group_status": "coalesce(m.status, '') COLLATE BINARY",
                "group_niche": "coalesce(n.slug, '') COLLATE BINARY",
                "group_agent": "coalesce(m.agent, '') COLLATE BINARY"}[name]

    def item_tally(self, scope: ItemScope, field: str | None) -> list[Row]:
        if not scope.type_ids:
            return []
        where, values = self._scope(scope)
        rows = self._all(
            f"""
            SELECT m.type_id AS type_id, m.status, n.slug AS niche, m.agent,
                   ({self._score(None)}) IS NOT NULL AS roi_scored,
                   {f"({self._score(field)}) IS NOT NULL" if field else "0"} AS field_scored,
                   count(*) AS n
            FROM fg_memories m LEFT JOIN fg_niches n ON n.id = m.niche_id
            WHERE {where}
            GROUP BY 1, 2, 3, 4, 5, 6
            ORDER BY 1, 2, 3, 4, 5, 6
            """, {**values, "field": field})
        return [{**r, "roi_scored": bool(r["roi_scored"]), "field_scored": bool(r["field_scored"])}
                for r in rows]

    def item_rows(self, scope: ItemScope, *, changed: bool, began: datetime,
                  order: list[tuple[str, bool]], after: list | None, field: str | None,
                  limit: int) -> list[Row]:
        if not scope.type_ids:
            return []
        where, values = self._scope(scope)
        touched = self._order_expr("touched", None)
        extra_join = ""
        if scope.board_stage is not None or scope.claimed_by is not None:
            extra_join = (" LEFT JOIN fg_board b_chg "
                          "ON b_chg.project_id = m.project_id AND b_chg.item_no = m.item_no")
            touched = f"max({touched}, coalesce(b_chg.updated_at, {touched}))"
        columns = [(self._order_expr(name, field), desc) for name, desc in order]
        keyset, keys = (keyset_after(columns, after, lambda k: f":{k}")
                        if after is not None else ("1", {}))
        return self._all(
            f"""
            SELECT {_ITEM_SELECT}
            FROM {_ITEM_FROM}{extra_join}
            WHERE {where} AND {touched} {'>=' if changed else '<'} :began AND {keyset}
            ORDER BY {', '.join(f"{c} {'DESC' if d else 'ASC'}" for c, d in columns)}
            LIMIT :limit
            """, {**values, **keys, "began": began, "limit": limit,
                  "field": field})

    def scored_times(self, scope: ItemScope, field: str | None) -> list[str | None]:
        if not scope.type_ids:
            return []
        where, values = self._scope(scope)
        rows = self._all("SELECT CASE WHEN json_type(m.fields, '$.scored_at') = 'text' "
                         "THEN json_extract(m.fields, '$.scored_at') END AS scored "
                         f"FROM fg_memories m WHERE {where} AND ({self._score(field)}) IS NOT NULL",
                         {**values, "field": field})
        return [r["scored"] for r in rows]  # text as stored (a column named like a time converts)

    def merged_into(self, project_id: str, item_no: int) -> list[int]:
        rows = self._all("SELECT from_item FROM fg_links WHERE project_id = :p "
                         "AND to_item = :n AND kind = 'merged_into' ORDER BY from_item",
                         {"p": project_id, "n": item_no})
        return [r["from_item"] for r in rows]

    def links_of(self, project_id: str, item_nos: list[int]) -> list[Row]:
        if not item_nos:
            return []
        return self._all(
            """
            SELECT l.from_item, l.to_item, l.kind,
                   EXISTS (SELECT 1 FROM fg_memories f WHERE f.project_id = l.project_id
                           AND f.item_no = l.from_item AND f.expired_at IS NULL) AS from_live,
                   EXISTS (SELECT 1 FROM fg_memories o WHERE o.project_id = l.project_id
                           AND o.item_no = l.to_item AND o.expired_at IS NULL) AS to_live
            FROM fg_links l
            WHERE l.project_id = :p
              AND (l.from_item IN (SELECT value FROM json_each(:items))
                   OR l.to_item IN (SELECT value FROM json_each(:items)))
            ORDER BY l.created_at, l.from_item, l.to_item, l.kind
            """,
            {"p": project_id, "items": item_nos},
        )

    def item_versions(self, project_id: str, item_no: int) -> list[Row]:
        return self._all(
            "SELECT id, content, body, status, origin, created_by, client, agent, source, "
            "recorded_at, expired_at FROM fg_memories WHERE project_id = :p "
            "AND item_no = :n ORDER BY recorded_at, id", {"p": project_id, "n": item_no})

    def niche_path(self, niche_id: str) -> str | None:
        row = self._one("SELECT slug FROM fg_niches WHERE id = :id", {"id": niche_id})
        return row["slug"] if row else None

    # ---- surfacing reads -------------------------------------------------------
    def pinned(self, project_id: str, niche_ids: list[str], type_slug: str | None) -> list[Row]:
        return self._all(
            f"""
            SELECT m.id AS id, m.item_no, t.slug AS type, m.content, n.slug AS niche,
                   {PROVENANCE}, t.priority, m.salience, m.valid_from
            FROM fg_memories m
            JOIN fg_types t ON t.id = m.type_id
            LEFT JOIN fg_niches n ON n.id = m.niche_id
            WHERE m.project_id = :project_id
              AND t.surfacing_policy = 'always' AND {_IN_FORCE}
              AND m.expired_at IS NULL AND m.tier = 'active'
              {_niche_clause(niche_ids)}
              {"AND t.slug = :type_slug" if type_slug else ""}
            ORDER BY t.priority DESC, m.salience DESC, m.valid_from DESC, m.id
            """,
            {"project_id": project_id, "niche_ids": niche_ids, "type_slug": type_slug},
        )

    def global_pinned(self, global_slug: str) -> list[Row]:
        return self._all(
            f"""
            SELECT m.id AS id, m.item_no, t.slug AS type, m.content,
                   {PROVENANCE}, t.priority, m.salience, m.valid_from
            FROM fg_memories m
            JOIN fg_types t ON t.id = m.type_id
            JOIN fg_projects p ON p.id = m.project_id AND p.slug = :slug
            WHERE t.surfacing_policy = 'always' AND {_IN_FORCE}
              AND m.niche_id IS NULL AND m.expired_at IS NULL AND m.tier = 'active'
            ORDER BY t.priority DESC, m.salience DESC, m.valid_from DESC, m.id
            """,
            {"slug": global_slug},
        )

    def proposed_rules(self, project_id: str, niche_ids: list[str],
                       type_slug: str | None) -> list[int]:
        rows = self._all(
            f"""
            SELECT m.item_no FROM fg_memories m JOIN fg_types t ON t.id = m.type_id
            WHERE m.project_id = :project_id AND t.surfacing_policy = 'always'
              AND m.status = 'proposed' AND m.expired_at IS NULL AND m.tier = 'active'
              {_niche_clause(niche_ids)}
              {"AND t.slug = :type_slug" if type_slug else ""}
            ORDER BY m.item_no
            """,
            {"project_id": project_id, "niche_ids": niche_ids, "type_slug": type_slug},
        )
        return [r["item_no"] for r in rows]

    def item_counts(self, project_id: str, open_statuses: list[str],
                    stale_statuses: list[str], stale_before: datetime) -> Row:
        return self._one(
            """
            SELECT count(*) AS open,
                   count(*) FILTER (WHERE m.status IN (SELECT value FROM json_each(:stale))
                       AND max(m.recorded_at, coalesce(m.last_touched_at, m.recorded_at))
                           < :before) AS stale
            FROM fg_memories m JOIN fg_types t ON t.id = m.type_id
            WHERE m.project_id = :p AND t.kind = 'item'
              AND t.archived_at IS NULL AND m.expired_at IS NULL AND m.tier = 'active'
              AND m.status IN (SELECT value FROM json_each(:open))
            """,
            {"p": project_id, "open": open_statuses, "stale": stale_statuses,
             "before": stale_before},
        )

    def references(self, project_id: str, niche_ids: list[str], type_slug: str | None,
                   limit: int) -> list[Row]:
        return self._all(
            f"""
            SELECT m.id AS id, m.item_no, t.slug AS type, m.content, n.slug AS niche,
                   {PROVENANCE}
            FROM fg_memories m
            JOIN fg_types t ON t.id = m.type_id
            LEFT JOIN fg_niches n ON n.id = m.niche_id
            WHERE m.project_id = :project_id
              AND t.surfacing_policy = 'reference'
              AND m.expired_at IS NULL AND m.tier = 'active'
              {_niche_clause(niche_ids)}
              {"AND t.slug = :type_slug" if type_slug else ""}
            ORDER BY t.priority DESC, m.salience DESC, m.valid_from DESC, m.id
            LIMIT :limit
            """,
            {"project_id": project_id, "niche_ids": niche_ids, "type_slug": type_slug,
             "limit": limit},
        )

    def digest(self, type_id: str, niche_ids: list[str], n: int) -> tuple[list[Row], int]:
        n = max(0, int(n))
        rows = self._all(
            f"""
            SELECT m.id AS id, m.item_no, m.content, n.slug AS niche, {PROVENANCE},
                   count(*) OVER () AS total
            FROM fg_memories m
            LEFT JOIN fg_niches n ON n.id = m.niche_id
            WHERE m.type_id = :type_id
              AND m.expired_at IS NULL AND m.tier = 'active'
              {_niche_clause(niche_ids)}
            ORDER BY m.recorded_at DESC, m.id
            LIMIT :n
            """,
            {"type_id": type_id, "niche_ids": niche_ids, "n": n},
        )
        return rows, int(rows[0]["total"]) if rows else 0

    def digests(self, type_limits: list[tuple[str, int]],
                niche_ids: list[str]) -> dict[str, tuple[list[Row], int]]:
        if not type_limits:
            return {}
        limits_map = {tid: max(0, int(n)) for tid, n in type_limits}
        rows = self._all(
            f"""
            WITH lim AS (
                SELECT key AS type_id, CAST(value AS INTEGER) AS max_n
                FROM json_each(:limits)
            ),
            ranked AS (
                SELECT m.type_id AS _tid, m.id AS id, m.item_no, m.content, n.slug AS niche,
                       {PROVENANCE},
                       row_number() OVER (PARTITION BY m.type_id ORDER BY m.recorded_at DESC, m.id) AS _rn,
                       count(*) OVER (PARTITION BY m.type_id) AS total,
                       l.max_n AS _max_n
                FROM fg_memories m
                JOIN lim l ON l.type_id = m.type_id
                LEFT JOIN fg_niches n ON n.id = m.niche_id
                WHERE m.expired_at IS NULL AND m.tier = 'active'
                  {_niche_clause(niche_ids)}
            )
            SELECT * FROM ranked WHERE _rn <= _max_n ORDER BY _tid, _rn
            """,
            {"limits": limits_map, "niche_ids": niche_ids},
        )
        out: dict[str, tuple[list[Row], int]] = {}
        for r in rows:
            tid = r.pop("_tid")
            r.pop("_rn", None)
            r.pop("_max_n", None)
            total = int(r["total"])
            bucket = out.setdefault(tid, ([], total))
            bucket[0].append(r)
        return out

    def recent(self, project_id: str, niche_ids: list[str] | None, type_ids: list[str],
               limit: int) -> list[Row]:
        if not type_ids:
            return []
        if niche_ids is None:
            nclause = ""
        elif niche_ids:
            nclause = ("AND (m.niche_id IN (SELECT value FROM json_each(:niche_ids)) "
                       "OR m.niche_id IS NULL)")
        else:
            nclause = "AND m.niche_id IS NULL"
        return self._all(
            f"""
            SELECT m.id AS id, m.item_no, t.slug AS type, m.content, n.slug AS niche
            FROM fg_memories m JOIN fg_types t ON t.id = m.type_id
            LEFT JOIN fg_niches n ON n.id = m.niche_id
            WHERE m.project_id = :project_id
              AND m.expired_at IS NULL AND m.tier = 'active'
              {nclause} AND m.type_id IN (SELECT value FROM json_each(:type_ids))
            ORDER BY m.recorded_at DESC, m.id
            LIMIT :limit
            """,
            {"project_id": project_id, "niche_ids": niche_ids or [], "type_ids": type_ids,
             "limit": limit},
        )

    def hydrate(self, memory_ids: list[str]) -> dict[str, Row]:
        if not memory_ids:
            return {}
        rows = self._all(f"SELECT {_ITEM_SELECT} FROM {_ITEM_FROM} "
                         "WHERE m.id IN (SELECT value FROM json_each(:ids))", {"ids": memory_ids})
        return {r["id"]: r for r in rows}

    def text_search(self, project_id: str, niche_ids: list[str] | None, type_ids: list[str],
                    query: str, limit: int, *, include_superseded: bool = False,
                    statuses: list[str] | None = None) -> list[ScoredId]:
        # Postgres' pg_text: half trigram similarity of the summary, half the term rank of
        # the summary or of the body at half weight, whichever is higher; a row qualifies
        # by similarity >= 0.3 or by any term.
        if not type_ids or not query.strip():
            return []
        terms = fts_query(query)
        live = (f"AND {HISTORY_VISIBLE}" if include_superseded
                else "AND m.expired_at IS NULL AND m.tier = 'active'")
        if niche_ids is None:
            nclause = ""
        elif niche_ids:
            nclause = ("AND (m.niche_id IN (SELECT value FROM json_each(:niche_ids)) "
                       "OR m.niche_id IS NULL)")
        else:
            nclause = "AND m.niche_id IS NULL"
        sclause = ("AND m.status IN (SELECT value FROM json_each(:statuses))"
                   if statuses is not None else "")
        close, qparams = self._close(query)
        scope = (f"m.project_id = :project_id AND m.type_id IN "
                 f"(SELECT value FROM json_each(:type_ids)) {live} {nclause} {sclause}")
        rows = self._all(
            f"""
            WITH {_term_hits(with_body=True, scope=scope) if terms else _NO_HITS}, {close},
            candidates AS (SELECT seq FROM close UNION SELECT seq FROM hits)
            SELECT id, {_W_TRGM} * sim + {_W_FTS} * max({_rank('ns')}, 0.5 * {_rank('nb')})
                       AS score
            FROM (
                SELECT m.id AS id, m.recorded_at, similarity(m.content, :q) AS sim,
                       h.seq AS matched, h.ns, h.nb
                FROM candidates c JOIN fg_memories m ON m.seq = c.seq
                LEFT JOIN hits h ON h.seq = m.seq
                WHERE {scope})
            WHERE sim >= {_TRGM_PREFILTER} OR matched IS NOT NULL
            ORDER BY score DESC, recorded_at DESC, id
            LIMIT :limit
            """,
            {"q": query, "terms": terms, "project_id": project_id, "type_ids": type_ids,
             "niche_ids": niche_ids or [], "statuses": statuses, "limit": limit, **qparams},
        )
        return [ScoredId(r["id"], float(r["score"] or 0.0)) for r in rows]

    def child_niche_pins(self, project_id: str, niche_path: str | None, limit: int) -> list[Row]:
        like = (niche_path + "/%") if niche_path else "%"
        not_deeper = (niche_path + "/%/%") if niche_path else "%/%"
        return self._all(
            f"""
            SELECT n.slug, count(m.id) AS pins
            FROM fg_memories m
            JOIN fg_types t ON t.id = m.type_id AND t.surfacing_policy = 'always'
            JOIN fg_niches n ON n.id = m.niche_id
            WHERE m.project_id = :p AND m.expired_at IS NULL AND m.tier = 'active'
              AND {_IN_FORCE}
              AND n.slug LIKE :like AND n.slug NOT LIKE :deeper
            GROUP BY n.slug HAVING count(m.id) > 0
            ORDER BY pins DESC, n.slug LIMIT :limit
            """,
            {"p": project_id, "like": like, "deeper": not_deeper, "limit": limit},
        )

    def claim_candidates(self, project_id: str, type_ids: list[str], topic: str, *,
                         include_superseded: bool, limit: int) -> list[Row]:
        # As Postgres: the best of the summary's and the claim's similarity and the
        # summary's term rank; a row qualifies by similarity or by any term.
        terms = fts_query(topic, column="summary")
        live = f"AND {HISTORY_VISIBLE}" if include_superseded else "AND m.expired_at IS NULL"
        scope = (f"m.project_id = :p AND m.type_id IN (SELECT value FROM json_each(:type_ids)) "
                 f"{live}")
        return self._all(
            f"""
            WITH {_term_hits(with_body=False, scope=scope) if terms else _NO_HITS}
            SELECT id, item_no, date, platform, claim, number,
                   max(sim_content, sim_claim, {_rank('ns')}) AS sim, is_active
            FROM (
                SELECT m.id AS id, m.item_no, m.recorded_at,
                       json_text(m.metadata, 'date') AS date,
                       json_text(m.metadata, 'platform') AS platform,
                       coalesce(json_text(m.metadata, 'claim'), m.content) AS claim,
                       json_text(m.metadata, 'number') AS number,
                       similarity(m.content, :q) AS sim_content,
                       similarity(coalesce(json_text(m.metadata, 'claim'), ''), :q) AS sim_claim,
                       (m.expired_at IS NULL) AS is_active, h.seq AS matched, h.ns
                FROM fg_memories m
                LEFT JOIN hits h ON h.seq = m.seq
                WHERE m.project_id = :p
                  AND m.type_id IN (SELECT value FROM json_each(:type_ids))
                  {live})
            WHERE sim_content >= {_TRGM_PREFILTER} OR matched IS NOT NULL
               OR sim_claim >= {_TRGM_PREFILTER}
            ORDER BY sim DESC, recorded_at DESC, id
            LIMIT :limit
            """,
            {"q": topic, "terms": terms, "p": project_id, "type_ids": type_ids,
             "limit": limit},
        )

    # ---- whole projects (export/import) -----------------------------------------
    def all_projects(self) -> list[Row]:
        return self._all(f"SELECT {', '.join(PROJECT_COLUMNS)} FROM fg_projects ORDER BY slug")

    def niche_rows(self, project_id: str) -> list[Row]:
        return self._all(f"SELECT {', '.join(NICHE_COLUMNS)} FROM fg_niches "
                         "WHERE project_id = :p ORDER BY slug", {"p": project_id})

    def version_rows(self, project_id: str) -> list[Row]:
        return self._all(f"SELECT {', '.join(VERSION_COLUMNS)} FROM fg_memories "
                         "WHERE project_id = :p ORDER BY item_no, recorded_at, id",
                         {"p": project_id})

    def link_rows(self, project_id: str) -> list[Row]:
        return self._all(f"SELECT {', '.join(LINK_COLUMNS)} FROM fg_links WHERE project_id = :p "
                         "ORDER BY from_item, to_item, kind", {"p": project_id})

    def holds_memories(self, project_id: str) -> bool:
        return bool(self._one(
            "SELECT EXISTS (SELECT 1 FROM fg_memories WHERE project_id = :p) "
            "OR EXISTS (SELECT 1 FROM fg_links WHERE project_id = :p) AS held",
            {"p": project_id})["held"])

    def applied_data_steps(self) -> list[str]:
        return [r["id"] for r in self._all(
            "SELECT id FROM fg_deploy_migrations WHERE status = 'applied' ORDER BY id")]

    def ids_in_use(self, ids: list[str]) -> dict[str, str]:
        if not ids:
            return {}
        rows = self._all(
            """
            SELECT id, 'project' AS kind FROM fg_projects
             WHERE id IN (SELECT value FROM json_each(:ids))
            UNION ALL
            SELECT id, 'niche' FROM fg_niches WHERE id IN (SELECT value FROM json_each(:ids))
            UNION ALL
            SELECT id, 'type' FROM fg_types WHERE id IN (SELECT value FROM json_each(:ids))
            UNION ALL
            SELECT id, 'version' FROM fg_memories WHERE id IN (SELECT value FROM json_each(:ids))
            """, {"ids": ids})
        return {r["id"]: r["kind"] for r in rows}

    # ---- coordination board -----------------------------------------------------
    def board_row(self, project_id: str, item_no: int) -> Row | None:
        return self._one(
            "SELECT * FROM fg_board WHERE project_id = :p AND item_no = :n",
            {"p": project_id, "n": item_no},
        )

    def board_rows_for_items(self, project_id: str, item_nos: list[int]) -> dict[int, Row]:
        if not item_nos:
            return {}
        rows = self._all(
            "SELECT * FROM fg_board WHERE project_id = :p "
            "AND item_no IN (SELECT value FROM json_each(:ns))",
            {"p": project_id, "ns": item_nos},
        )
        return {r["item_no"]: r for r in rows}

    def board_list(self, project_id: str, *, niche_ids: list[str] | None = None,
                   include_project_wide: bool = True, stage: str | None = None,
                   holder: str | None = None, stale_at: datetime | None = None,
                   include_done: bool = False, limit: int | None = None) -> list[Row]:
        where = ["b.project_id = :p", "p.archived_at IS NULL",
                 "m.expired_at IS NULL", "m.tier = 'active'"]
        values: dict[str, Any] = {"p": project_id}
        if niche_ids is not None:
            if include_project_wide:
                if niche_ids:
                    where.append("(m.niche_id IN (SELECT value FROM json_each(:niches)) "
                                 "OR m.niche_id IS NULL)")
                    values["niches"] = niche_ids
                else:
                    where.append("m.niche_id IS NULL")
            else:
                if not niche_ids:
                    return []
                where.append("m.niche_id IN (SELECT value FROM json_each(:niches))")
                values["niches"] = niche_ids
        if stage == "active":
            where.append("(b.stage IN ('in_progress', 'blocked') OR b.holder IS NOT NULL)")
        elif stage is not None:
            where.append("b.stage = :stage")
            values["stage"] = stage
        elif not include_done:
            where.append("(b.stage NOT IN ('done', 'dropped') OR b.holder IS NOT NULL)")
        if holder == "stale":
            where.append("b.holder IS NOT NULL AND b.lease_expires_at <= :stale_at")
            values["stale_at"] = stale_at
        elif holder == "any":
            where.append("b.holder IS NOT NULL")
        elif holder is not None:
            where.append("b.holder = :holder")
            values["holder"] = holder
        lim_sql = ""
        if limit is not None:
            lim_sql = "\n            LIMIT :lim"
            values["lim"] = max(0, int(limit))
        return self._all(
            f"""
            SELECT b.project_id, b.item_no, b.stage, b.blocked_on, b.holder,
                   b.claimed_at, b.heartbeat_at, b.lease_expires_at, b.lease_ttl_seconds,
                   b.summary, b.updated_by_agent, b.updated_by_actor, b.updated_by_client,
                   b.updated_origin, b.updated_at,
                   m.id AS memory_id, m.content AS item_content, m.status AS item_status,
                   t.slug AS item_type, t.kind AS item_kind, n.slug AS niche,
                   count(*) OVER () AS total_rows
            FROM fg_board b
            JOIN fg_projects p ON p.id = b.project_id
            JOIN fg_memories m ON m.project_id = b.project_id AND m.item_no = b.item_no
            JOIN fg_types t ON t.id = m.type_id
            LEFT JOIN fg_niches n ON n.id = m.niche_id
            WHERE {' AND '.join(where)}
            ORDER BY b.updated_at DESC, b.item_no ASC{lim_sql}
            """,
            values,
        )

    def board_counts(self, *, project_id: str | None = None,
                     niche_ids: list[str] | None = None,
                     now: datetime | None = None) -> dict[str, int]:
        where = ["p.archived_at IS NULL", "m.expired_at IS NULL", "m.tier = 'active'"]
        values: dict[str, Any] = {"now": now or utcnow()}
        if project_id is not None:
            where.append("b.project_id = :p")
            values["p"] = project_id
        if niche_ids is not None:
            if not niche_ids:
                return {"active": 0, "stale": 0, "blocked": 0}
            where.append("m.niche_id IN (SELECT value FROM json_each(:niches))")
            values["niches"] = niche_ids
        row = self._one(
            f"""
            SELECT
                coalesce(sum(CASE WHEN b.stage IN ('in_progress', 'blocked')
                                       OR b.holder IS NOT NULL THEN 1 ELSE 0 END), 0) AS active,
                coalesce(sum(CASE WHEN b.holder IS NOT NULL
                                       AND b.lease_expires_at <= :now THEN 1 ELSE 0 END), 0) AS stale,
                coalesce(sum(CASE WHEN b.stage = 'blocked' THEN 1 ELSE 0 END), 0) AS blocked
            FROM fg_board b
            JOIN fg_memories m ON m.project_id = b.project_id AND m.item_no = b.item_no
            JOIN fg_projects p ON p.id = b.project_id
            WHERE {' AND '.join(where)}
            """,
            values,
        )
        return {
            "active": int(row["active"]),
            "stale": int(row["stale"]),
            "blocked": int(row["blocked"]),
        }

    def board_trail(self, project_id: str, item_no: int, limit: int = 10) -> list[Row]:
        return self._all(
            "SELECT * FROM fg_board_trail WHERE project_id = :p AND item_no = :n "
            "ORDER BY at DESC, id DESC LIMIT :lim",
            {"p": project_id, "n": item_no, "lim": limit},
        )

    def board_trails_for_items(self, project_id: str, item_nos: list[int],
                               limit: int = 10) -> dict[int, list[Row]]:
        if not item_nos or limit <= 0:
            return {}
        rows = self._all(
            """
            SELECT id, project_id, item_no, action, stage, blocked_on, agent, actor,
                   client, origin, summary, at
            FROM (
                SELECT *, row_number() OVER (
                    PARTITION BY item_no ORDER BY at DESC, id DESC
                ) AS rn
                FROM fg_board_trail
                WHERE project_id = :p
                  AND item_no IN (SELECT value FROM json_each(:ns))
            ) ranked
            WHERE rn <= :lim
            ORDER BY item_no ASC, at DESC, id DESC
            """,
            {"p": project_id, "ns": item_nos, "lim": limit},
        )
        out: dict[int, list[Row]] = {}
        for r in rows:
            out.setdefault(r["item_no"], []).append(r)
        return out

    # ---- handoff notes ----------------------------------------------------------
    def note_by_id(self, note_id: str) -> Row | None:
        return self._one(
            """
            SELECT n.id, n.project_id, p.slug AS project, n.item_no, n.niche_id,
                   ni.slug AS niche, n.from_agent, n.from_actor, n.from_client,
                   n.origin, n.to_agent, n.body, n.created_at, n.expires_at,
                   n.acked_at, n.acked_by_agent, n.acked_by_actor, n.acked_origin
            FROM fg_notes n
            JOIN fg_projects p ON p.id = n.project_id
            LEFT JOIN fg_niches ni ON ni.id = n.niche_id
            WHERE n.id = :id
            """,
            {"id": note_id},
        )

    def notes_list(
        self, project_id: str, *, niche_ids: list[str] | None = None,
        include_project_wide: bool = True, item_no: int | None = None,
        to_agent: str | None = None, from_agent: str | None = None,
        for_recipient: str | None = None, only_unaddressed: bool = False,
        now: datetime, include_acked: bool = False, include_expired: bool = False,
        limit: int = 50,
    ) -> list[Row]:
        where = ["n.project_id = :p", "p.archived_at IS NULL"]
        values: dict[str, Any] = {"p": project_id, "now": now, "lim": limit}
        if not include_acked:
            where.append("n.acked_at IS NULL")
        if not include_expired:
            where.append("n.expires_at > :now")
        if niche_ids is not None and to_agent is None and for_recipient is not None:
            # Direct notes to this agent deliver across departments; broadcasts stay scoped.
            values["recip"] = for_recipient
            if include_project_wide:
                if niche_ids:
                    where.append(
                        "(n.to_agent = :recip OR "
                        "(n.to_agent IS NULL AND "
                        "(n.niche_id IN (SELECT value FROM json_each(:niches)) OR n.niche_id IS NULL)))"
                    )
                    values["niches"] = niche_ids
                else:
                    where.append("(n.to_agent = :recip OR (n.to_agent IS NULL AND n.niche_id IS NULL))")
            else:
                if niche_ids:
                    where.append(
                        "(n.to_agent = :recip OR "
                        "(n.to_agent IS NULL AND n.niche_id IN (SELECT value FROM json_each(:niches))))"
                    )
                    values["niches"] = niche_ids
                else:
                    where.append("n.to_agent = :recip")
        else:
            if niche_ids is not None:
                if include_project_wide:
                    if niche_ids:
                        where.append("(n.niche_id IN (SELECT value FROM json_each(:niches)) "
                                     "OR n.niche_id IS NULL)")
                        values["niches"] = niche_ids
                    else:
                        where.append("n.niche_id IS NULL")
                else:
                    if not niche_ids:
                        return []
                    where.append("n.niche_id IN (SELECT value FROM json_each(:niches))")
                    values["niches"] = niche_ids
            if to_agent is not None:
                where.append("n.to_agent = :to_agent")
                values["to_agent"] = to_agent
            elif for_recipient is not None:
                where.append("(n.to_agent IS NULL OR n.to_agent = :recip)")
                values["recip"] = for_recipient
            elif only_unaddressed:
                where.append("n.to_agent IS NULL")
        if item_no is not None:
            where.append("n.item_no = :item_no")
            values["item_no"] = item_no
        if from_agent is not None:
            where.append("n.from_agent = :from_agent")
            values["from_agent"] = from_agent
        return self._all(
            f"""
            SELECT n.id, n.project_id, p.slug AS project, n.item_no, n.niche_id,
                   ni.slug AS niche, n.from_agent, n.from_actor, n.from_client,
                   n.origin, n.to_agent, n.body, n.created_at, n.expires_at,
                   n.acked_at, n.acked_by_agent, n.acked_by_actor, n.acked_origin
            FROM fg_notes n
            JOIN fg_projects p ON p.id = n.project_id
            LEFT JOIN fg_niches ni ON ni.id = n.niche_id
            WHERE {' AND '.join(where)}
            ORDER BY n.created_at DESC, n.id DESC
            LIMIT :lim
            """,
            values,
        )

    def notes_counts(
        self, *, project_id: str | None = None, niche_ids: list[str] | None = None,
        now: datetime | None = None,
    ) -> dict[str, int]:
        where = ["p.archived_at IS NULL", "n.acked_at IS NULL", "n.expires_at > :now"]
        values: dict[str, Any] = {"now": now or utcnow()}
        if project_id is not None:
            where.append("n.project_id = :p")
            values["p"] = project_id
        if niche_ids is not None:
            if not niche_ids:
                return {"unread": 0}
            where.append("n.niche_id IN (SELECT value FROM json_each(:niches))")
            values["niches"] = niche_ids
        row = self._one(
            f"""
            SELECT count(*) AS unread
            FROM fg_notes n
            JOIN fg_projects p ON p.id = n.project_id
            WHERE {' AND '.join(where)}
            """,
            values,
        )
        return {"unread": int(row["unread"])}


# A bulk load (an import) writes the trigram index for many versions at once: about 280
# rows a version, which one statement per version lands at random places in its B-trees.
# Collected, sorted by trigram and written a batch per statement, they land in index
# order, with a page cache that holds what they touch (SQLite's default is 2 MiB; it
# grows only as pages are read, and frees them when the size is set back). Measured on
# real text, 2,354 versions imported in 25 s a statement per version at the default
# cache, 11 s with this cache, 2.6 s sorted in batches. A batch holds at most this many
# rows (memory stays bounded, however large one project is).
_BULK_CACHE_KIB = 262_144
_TRIGRAM_BATCH = 500_000


# Every column of a memory row but the FTS rowid: the protocol's full row.
_MEMORY_ROW = ", ".join((
    "id", "project_id", "niche_id", "type_id", "subject", "content", "metadata", "salience",
    "tier", "valid_from", "valid_to", "recorded_at", "expired_at", "supersedes_id",
    "superseded_by_id", "dedup_hash", "external_id", "embedding_status", "source",
    "created_by", "created_at", "updated_at", "item_no", "body", "fields", "status",
    "origin", "client", "agent", "last_touched_at", "last_surfaced_at"))


# --------------------------------------------------------------------------- writes


class SqliteWrite(SqliteRead):
    """One write transaction. It holds the database's write lock from its first
    statement, so what it read stays what it decided on until it commits."""

    def __init__(self, conn: sqlite3.Connection, now: datetime) -> None:
        super().__init__(conn)
        self._now = now

    def now(self) -> datetime:
        return self._now

    def _run(self, sql: str, values: dict[str, Any] | None = None) -> int:
        return self.conn.execute(sql, params(values or {})).rowcount

    def lock_live(self, memory_id: str) -> Row | None:
        return self._one(f"SELECT {_MEMORY_ROW} FROM fg_memories WHERE id = :id "
                         "AND expired_at IS NULL", {"id": memory_id})

    def lock_item_head(self, project_id: str, item_no: int) -> Row | None:
        return self.item_head(project_id, item_no)

    def item_version_ids(self, project_id: str, item_no: int) -> list[str]:
        return [r["id"] for r in self._all(
            "SELECT id FROM fg_memories WHERE project_id = :p AND item_no = :n "
            "ORDER BY recorded_at, id", {"p": project_id, "n": item_no})]

    def add_link(self, project_id: str, from_item: int, to_item: int, kind: str,
                 created_by: str | None) -> None:
        self._run("INSERT INTO fg_links (project_id, from_item, to_item, kind, created_by, "
                  "created_at) VALUES (:p, :f, :t, :k, :by, :now) ON CONFLICT DO NOTHING",
                  {"p": project_id, "f": from_item, "t": to_item, "k": kind,
                   "by": created_by, "now": self._now})

    def repoint_merges(self, project_id: str, old_target: int, new_target: int) -> None:
        self._run(
            """
            INSERT INTO fg_links (project_id, from_item, to_item, kind, created_by, created_at)
            SELECT project_id, from_item, :new, kind, created_by, created_at FROM fg_links
            WHERE project_id = :p AND to_item = :old AND kind = 'merged_into'
              AND from_item <> :new
            ON CONFLICT DO NOTHING
            """, {"p": project_id, "old": old_target, "new": new_target})
        self._run("DELETE FROM fg_links WHERE project_id = :p AND to_item = :old "
                  "AND kind = 'merged_into'", {"p": project_id, "old": old_target})

    def drop_links(self, project_id: str, item_nos: list[int]) -> None:
        self._run("DELETE FROM fg_links WHERE project_id = :p "
                  "AND (from_item IN (SELECT value FROM json_each(:n)) "
                  "OR to_item IN (SELECT value FROM json_each(:n)))",
                  {"p": project_id, "n": item_nos})

    def unlink(self, project_id: str, from_item: int, kind: str) -> None:
        self._run("DELETE FROM fg_links WHERE project_id = :p AND from_item = :f "
                  "AND kind = :k", {"p": project_id, "f": from_item, "k": kind})

    def insert_project(self, slug: str, title: str | None, description: str | None,
                       metadata: dict[str, Any]) -> Row | None:
        return self._one(
            "INSERT INTO fg_projects (id, slug, title, description, metadata, created_at, "
            "updated_at) VALUES (:id, :slug, :title, :d, :m, :now, :now) "
            "ON CONFLICT (slug) DO NOTHING RETURNING *",
            {"id": str(uuid.uuid4()), "slug": slug, "title": title, "d": description,
             "m": metadata, "now": self._now},
        )

    def ensure_niche(self, project_id: str, slug: str) -> Row:
        return self._one(
            "INSERT INTO fg_niches (id, project_id, slug, created_at, updated_at) "
            "VALUES (:id, :p, :s, :now, :now) ON CONFLICT (project_id, slug) DO NOTHING "
            "RETURNING *",
            {"id": str(uuid.uuid4()), "p": project_id, "s": slug, "now": self._now},
        ) or self.niche(project_id, slug)

    def insert_type(self, project_id: str, slug: str, *, kind: str, title: str | None,
                    description: str | None, surfacing_policy: str, merge_mode: str, subject_keys: list[str],
                    priority: int, digest_n: int, char_limit: int | None,
                    content_schema: dict[str, Any] | None) -> Row:
        return self._one(
            """
            INSERT INTO fg_types
                (id, project_id, slug, kind, title, description, surfacing_policy, merge_mode,
                 subject_keys, priority, digest_n, char_limit, content_schema, created_at,
                 updated_at)
            VALUES (:id, :p, :slug, :kind, :title, :d, :policy, :mode, :keys, :priority,
                    :digest_n, :char_limit, :schema, :now, :now)
            ON CONFLICT (project_id, slug) DO UPDATE SET updated_at = :now
            RETURNING *
            """,
            {"id": str(uuid.uuid4()), "p": project_id, "slug": slug, "kind": kind,
             "title": title, "d": description, "policy": surfacing_policy, "mode": merge_mode,
             "keys": list(subject_keys), "priority": priority, "digest_n": digest_n,
             "char_limit": char_limit,
             "schema": content_schema if content_schema is not None else None,
             "now": self._now},
        )

    def _insert(self, fields: dict[str, Any], *, supersedes_id: str | None = None) -> Row:
        # What Postgres' 0010 trigger does: a version continues its predecessor's item,
        # anything else draws the project's next number. (The trigger's default status
        # serves older builds; this build's core always writes the status.)
        if supersedes_id is not None:
            item_no = self._one("SELECT item_no FROM fg_memories WHERE id = :id",
                                {"id": supersedes_id})["item_no"]
        else:
            item_no = self._one(
                "UPDATE fg_projects SET next_item_no = next_item_no + 1 WHERE id = :p "
                "RETURNING next_item_no - 1 AS n", {"p": fields["project_id"]})["n"]
        new_id = str(uuid.uuid4())
        # JSON columns as Postgres' Json() adapts them: None is the JSON value null.
        values = {**{c: fields[c] for c in _MEMORY_COLUMNS},
                  **{c: to_json(fields[c]) for c in ("metadata", "fields")},
                  "id": new_id,
                  "item_no": item_no, "supersedes_id": supersedes_id, "now": self._now}
        columns = (*_MEMORY_COLUMNS, "id", "item_no", "supersedes_id")
        seq = self.conn.execute(
            f"INSERT INTO fg_memories ({', '.join(columns)}, valid_from, recorded_at, "
            f"created_at, updated_at) VALUES ({', '.join(':' + c for c in columns)}, "
            ":now, :now, :now, :now)", params(values)).lastrowid
        self._run("INSERT INTO fg_memory_trigrams (trigram, seq) "
                  "SELECT value, :seq FROM json_each(:grams)",
                  {"seq": seq, "grams": sorted(trigram.trigrams(fields["content"]))})
        return {"id": new_id, "valid_from": self._now, "item_no": item_no}

    def insert_memory(self, **fields: Any) -> Row:
        return self._insert(fields)

    def supersede(self, old_id: str, **fields: Any) -> Row:
        # Expire the old live row FIRST so the live-uniqueness indexes admit the new one.
        self._run("UPDATE fg_memories SET expired_at = :now, updated_at = :now WHERE id = :id",
                  {"id": old_id, "now": self._now})
        new = self._insert(fields, supersedes_id=old_id)
        self._run("UPDATE fg_memories SET valid_to = :to, superseded_by_id = :new "
                  "WHERE id = :id", {"to": new["valid_from"], "new": new["id"], "id": old_id})
        return new

    def bump_salience(self, memory_id: str) -> None:
        self._run("UPDATE fg_memories SET salience = salience + 0.1, last_touched_at = :now, "
                  "updated_at = :now WHERE id = :id", {"id": memory_id, "now": self._now})

    def soft_forget(self, memory_id: str) -> str | None:
        row = self._one(
            "UPDATE fg_memories SET expired_at = :now, valid_to = :now, updated_at = :now "
            "WHERE id = :id AND expired_at IS NULL RETURNING id",
            {"id": memory_id, "now": self._now})
        return row["id"] if row else None

    def memory_ref(self, memory_id: str) -> Row | None:
        return self._one("SELECT id, project_id, type_id FROM fg_memories WHERE id = :id",
                         {"id": memory_id})

    def delete_memory(self, memory_id: str) -> None:
        self._run("DELETE FROM fg_memories WHERE id = :id", {"id": memory_id})

    def audit(self, memory_id: str, action: str, actor: str | None, detail: dict) -> None:
        self._run("INSERT INTO fg_audit_log (memory_id, action, actor, detail, at) "
                  "VALUES (:m, :a, :actor, :d, :now)",
                  {"m": memory_id, "a": action, "actor": actor, "d": detail, "now": self._now})

    def archive_expired(self, older_than_days: int) -> int:
        return self._run(
            "UPDATE fg_memories SET tier = 'archive', updated_at = :now "
            "WHERE expired_at IS NOT NULL AND expired_at < :cutoff AND tier <> 'archive'",
            {"now": self._now, "cutoff": self._now - timedelta(days=older_than_days)})

    # ---- restoring an export ------------------------------------------------------
    def lock_project(self, slug: str) -> Row | None:
        return self.project(slug)  # this transaction already holds the file's write lock

    def _restore(self, table: str, columns: tuple[str, ...], row: Row) -> None:
        self._run(f"INSERT INTO {table} ({', '.join(columns)}) "
                  f"VALUES ({', '.join(':' + c for c in columns)})",
                  {c: _restore_value(c, row[c]) for c in columns})

    def drop_empty_project(self, project_id: str) -> None:
        # its niches and types go with it (ON DELETE CASCADE); it holds no versions or links
        self._run("DELETE FROM fg_projects WHERE id = :p", {"p": project_id})

    def restore_project(self, row: Row) -> None:
        self._restore("fg_projects", PROJECT_COLUMNS, row)

    def restore_niche(self, row: Row) -> None:
        self._restore("fg_niches", NICHE_COLUMNS, row)

    def restore_type(self, row: Row) -> None:
        self._restore("fg_types", TYPE_COLUMNS, row)

    def restore_versions(self, versions: list[tuple[Row, bytes]]) -> None:
        # superseded_by_id waits until the successor exists (set_successors): it
        # references a later row, and foreign keys are on.
        columns = [c for c in VERSION_COLUMNS if c != "superseded_by_id"]
        insert = (f"INSERT INTO fg_memories ({', '.join(columns)}, dedup_hash) "
                  f"VALUES ({', '.join(':' + c for c in columns)}, :dedup_hash)")
        before = self.conn.execute("PRAGMA cache_size").fetchone()["cache_size"]
        self.conn.execute(f"PRAGMA cache_size = -{_BULK_CACHE_KIB}")
        grams: list[tuple[str, int]] = []
        try:
            for row, dedup_hash in versions:
                seq = self.conn.execute(insert, params(
                    {**{c: _restore_value(c, row[c]) for c in columns},
                     "dedup_hash": dedup_hash})).lastrowid
                grams.extend((g, seq) for g in trigram.trigrams(row["content"]))
                if len(grams) >= _TRIGRAM_BATCH:
                    self._index_trigrams(grams)
            self._index_trigrams(grams)
        finally:
            self.conn.execute(f"PRAGMA cache_size = {int(before)}")

    def _index_trigrams(self, grams: list[tuple[str, int]]) -> None:
        """Write (trigram, seq) rows in index order, in one statement, and empty the list."""
        if grams:
            grams.sort()
            self._run("INSERT INTO fg_memory_trigrams (trigram, seq) SELECT "
                      "json_extract(value, '$[0]'), json_extract(value, '$[1]') "
                      "FROM json_each(:rows)", {"rows": grams})
            grams.clear()

    def set_successors(self, pairs: list[tuple[str, str]]) -> None:
        self.conn.executemany("UPDATE fg_memories SET superseded_by_id = ? WHERE id = ?",
                              [(successor, memory) for memory, successor in pairs])

    def restore_links(self, project_id: str, links: list[Row]) -> None:
        self.conn.executemany(
            "INSERT INTO fg_links (project_id, from_item, to_item, kind, created_by, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?)",
            [(project_id, r["from_item"], r["to_item"], r["kind"], r["created_by"],
              to_text(r["created_at"])) for r in links])

    # ---- coordination board writes ----------------------------------------------
    def lock_board_row(self, project_id: str, item_no: int) -> Row | None:
        return self.board_row(project_id, item_no)

    def upsert_board(
        self, project_id: str, item_no: int, *, stage: str, blocked_on: str | None,
        holder: str | None, claimed_at: datetime | None, heartbeat_at: datetime | None,
        lease_expires_at: datetime | None, lease_ttl_seconds: int | None,
        summary: str | None, updated_by_agent: str | None, updated_by_actor: str | None,
        updated_by_client: str | None, updated_origin: str,
    ) -> Row:
        return self._one(
            """
            INSERT INTO fg_board (
                project_id, item_no, stage, blocked_on, holder, claimed_at,
                heartbeat_at, lease_expires_at, lease_ttl_seconds, summary,
                updated_by_agent, updated_by_actor, updated_by_client, updated_origin,
                updated_at
            ) VALUES (
                :p, :n, :stage, :blocked_on, :holder, :claimed_at,
                :heartbeat_at, :lease_expires_at, :lease_ttl_seconds, :summary,
                :agent, :actor, :client, :origin, :now
            )
            ON CONFLICT (project_id, item_no) DO UPDATE SET
                stage = excluded.stage,
                blocked_on = excluded.blocked_on,
                holder = excluded.holder,
                claimed_at = excluded.claimed_at,
                heartbeat_at = excluded.heartbeat_at,
                lease_expires_at = excluded.lease_expires_at,
                lease_ttl_seconds = excluded.lease_ttl_seconds,
                summary = excluded.summary,
                updated_by_agent = excluded.updated_by_agent,
                updated_by_actor = excluded.updated_by_actor,
                updated_by_client = excluded.updated_by_client,
                updated_origin = excluded.updated_origin,
                updated_at = excluded.updated_at
            RETURNING *
            """,
            {
                "p": project_id, "n": item_no, "stage": stage, "blocked_on": blocked_on,
                "holder": holder, "claimed_at": claimed_at, "heartbeat_at": heartbeat_at,
                "lease_expires_at": lease_expires_at, "lease_ttl_seconds": lease_ttl_seconds,
                "summary": summary, "agent": updated_by_agent, "actor": updated_by_actor,
                "client": updated_by_client, "origin": updated_origin, "now": self._now,
            },
        )

    def append_board_trail(
        self, project_id: str, item_no: int, *, action: str, stage: str | None,
        blocked_on: str | None, agent: str | None, actor: str | None, client: str | None,
        origin: str, summary: str, max_entries: int = 10,
    ) -> Row:
        row = self._one(
            """
            INSERT INTO fg_board_trail (
                id, project_id, item_no, action, stage, blocked_on,
                agent, actor, client, origin, summary, at
            ) VALUES (
                :id, :p, :n, :action, :stage, :blocked_on,
                :agent, :actor, :client, :origin, :summary, :now
            )
            RETURNING *
            """,
            {
                "id": str(uuid.uuid4()), "p": project_id, "n": item_no, "action": action,
                "stage": stage, "blocked_on": blocked_on, "agent": agent, "actor": actor,
                "client": client, "origin": origin, "summary": summary, "now": self._now,
            },
        )
        self._run(
            """
            DELETE FROM fg_board_trail
            WHERE project_id = :p AND item_no = :n AND id <> :keep AND id NOT IN (
                SELECT id FROM fg_board_trail
                WHERE project_id = :p AND item_no = :n AND id <> :keep
                ORDER BY at DESC, id DESC
                LIMIT :lim
            )
            """,
            {"p": project_id, "n": item_no, "keep": row["id"], "lim": max(0, max_entries - 1)},
        )
        return row

    def delete_board(self, project_id: str, item_nos: list[int], *,
                     include_trail: bool = False) -> None:
        if not item_nos:
            return
        self._run(
            "DELETE FROM fg_board WHERE project_id = :p "
            "AND item_no IN (SELECT value FROM json_each(:ns))",
            {"p": project_id, "ns": item_nos},
        )
        if include_trail:
            self._run(
                "DELETE FROM fg_board_trail WHERE project_id = :p "
                "AND item_no IN (SELECT value FROM json_each(:ns))",
                {"p": project_id, "ns": item_nos},
            )

    def repoint_board_blocker(self, project_id: str, old_item_no: int,
                              new_item_no: int | None) -> None:
        old_ref = f"#{old_item_no}"
        if new_item_no is None:
            self._run(
                "UPDATE fg_board SET blocked_on = NULL, updated_at = :now "
                "WHERE project_id = :p AND blocked_on = :old",
                {"p": project_id, "old": old_ref, "now": self._now},
            )
            return
        new_ref = f"#{new_item_no}"
        self._run(
            "UPDATE fg_board "
            "SET blocked_on = CASE WHEN item_no = :new_no THEN NULL ELSE :new_ref END, "
            "    updated_at = :now "
            "WHERE project_id = :p AND blocked_on = :old",
            {"p": project_id, "old": old_ref, "new_no": new_item_no,
             "new_ref": new_ref, "now": self._now},
        )

    # ---- handoff note writes ----------------------------------------------------
    def lock_notes_project(self, project_id: str) -> None:
        # BEGIN IMMEDIATE already serializes SQLite writers.
        pass

    def lock_tenant_quota(self, tenant_id: str) -> None:
        pass

    def count_recent_notes(self, project_id: str, *, from_agent: str | None,
                           from_actor: str | None, since: datetime) -> int:
        if from_agent is not None:
            row = self._one(
                "SELECT count(*) AS n FROM fg_notes "
                "WHERE project_id = :p AND from_agent = :a AND created_at >= :since",
                {"p": project_id, "a": from_agent, "since": since},
            )
        elif from_actor is not None:
            row = self._one(
                "SELECT count(*) AS n FROM fg_notes "
                "WHERE project_id = :p AND from_agent IS NULL AND from_actor = :act "
                "  AND created_at >= :since",
                {"p": project_id, "act": from_actor, "since": since},
            )
        else:
            row = self._one(
                "SELECT count(*) AS n FROM fg_notes "
                "WHERE project_id = :p AND from_agent IS NULL AND from_actor IS NULL "
                "  AND created_at >= :since",
                {"p": project_id, "since": since},
            )
        return int(row["n"])

    def count_active_notes(self, project_id: str, *, now: datetime) -> int:
        row = self._one(
            "SELECT count(*) AS n FROM fg_notes "
            "WHERE project_id = :p AND acked_at IS NULL AND expires_at > :now",
            {"p": project_id, "now": now},
        )
        return int(row["n"])

    def insert_note(
        self, project_id: str, *, item_no: int | None, niche_id: str | None,
        from_agent: str | None, from_actor: str | None, from_client: str | None,
        origin: str, to_agent: str | None, body: str, expires_at: datetime,
    ) -> Row:
        note_id = str(uuid.uuid4())
        return self._one(
            """
            INSERT INTO fg_notes (
                id, project_id, item_no, niche_id, from_agent, from_actor, from_client,
                origin, to_agent, body, created_at, expires_at
            ) VALUES (
                :id, :p, :item_no, :niche_id, :from_agent, :from_actor, :from_client,
                :origin, :to_agent, :body, :now, :expires_at
            )
            RETURNING id, project_id, item_no, niche_id, from_agent, from_actor, from_client,
                      origin, to_agent, body, created_at, expires_at, acked_at,
                      acked_by_agent, acked_by_actor, acked_origin
            """,
            {
                "id": note_id, "p": project_id, "item_no": item_no, "niche_id": niche_id,
                "from_agent": from_agent, "from_actor": from_actor, "from_client": from_client,
                "origin": origin, "to_agent": to_agent, "body": body,
                "now": self._now, "expires_at": expires_at,
            },
        )

    def ack_note(
        self, note_id: str, *, acked_by_agent: str | None,
        acked_by_actor: str | None, acked_origin: str,
    ) -> Row | None:
        return self._one(
            """
            UPDATE fg_notes
            SET acked_at = :now, acked_by_agent = :agent,
                acked_by_actor = :actor, acked_origin = :origin
            WHERE id = :id AND acked_at IS NULL
            RETURNING id, project_id, item_no, niche_id, from_agent, from_actor, from_client,
                      origin, to_agent, body, created_at, expires_at, acked_at,
                      acked_by_agent, acked_by_actor, acked_origin
            """,
            {
                "id": note_id, "now": self._now, "agent": acked_by_agent,
                "actor": acked_by_actor, "origin": acked_origin,
            },
        )

    def ack_item_notes(
        self, project_id: str, item_no: int, *, acked_by_agent: str | None,
        acked_by_actor: str | None, acked_origin: str,
    ) -> int:
        return int(self._run(
            "UPDATE fg_notes SET acked_at = :now, acked_by_agent = :agent, "
            "acked_by_actor = :actor, acked_origin = :origin "
            "WHERE project_id = :p AND item_no = :n AND acked_at IS NULL",
            {
                "now": self._now, "agent": acked_by_agent, "actor": acked_by_actor,
                "origin": acked_origin, "p": project_id, "n": item_no,
            },
        ) or 0)

    def repoint_item_notes(self, project_id: str, old_item_no: int,
                           new_item_no: int) -> int:
        return int(self._run(
            "UPDATE fg_notes SET item_no = :new_n "
            "WHERE project_id = :p AND item_no = :old_n",
            {"p": project_id, "old_n": old_item_no, "new_n": new_item_no},
        ) or 0)

    def delete_item_notes(self, project_id: str, item_nos: list[int]) -> int:
        if not item_nos:
            return 0
        return int(self._run(
            "DELETE FROM fg_notes WHERE project_id = :p "
            "AND item_no IN (SELECT value FROM json_each(:ns))",
            {"p": project_id, "ns": item_nos},
        ) or 0)


# --------------------------------------------------------------------------- the store


def _retryable(exc: BaseException) -> bool:
    if isinstance(exc, sqlite3.IntegrityError):
        return "UNIQUE constraint failed" in str(exc)
    if isinstance(exc, sqlite3.OperationalError):
        message = str(exc)
        return "database is locked" in message or "database is busy" in message
    return False


class SQLiteStore:
    dialect = "sqlite"

    def __init__(self, settings: Settings, path: str) -> None:
        if settings.embeddings_enabled:
            # Never a silent fallback: semantic search was asked for and can't be served.
            raise ServerOnly("embeddings (EMBEDDINGS=on) need Postgres with pgvector; "
                             "DATABASE_URL names a SQLite file")
        self._settings = settings
        self.path = path

    def _conn(self) -> sqlite3.Connection:
        return _connection(self.path, self._settings)

    @contextlib.contextmanager
    def read(self) -> Iterator[SqliteRead]:
        conn = self._conn()
        if not conn.in_transaction:  # a write's own reads were checked when it began
            _check_level(conn)
        yield SqliteRead(conn)

    @contextlib.contextmanager
    def snapshot(self) -> Iterator[SqliteRead]:
        conn = self._conn()
        if conn.in_transaction:  # inside this thread's write: its view is already one
            yield SqliteRead(conn)
            return
        # A deferred transaction reads one WAL snapshot from its first read to its end,
        # and holds no write lock: writers go on, unseen.
        conn.execute("BEGIN")
        try:
            _check_level(conn)  # the snapshot's first read: the level it will see
            yield SqliteRead(conn)
        finally:
            if conn.in_transaction:
                conn.execute("COMMIT")

    @contextlib.contextmanager
    def write(self) -> Iterator[SqliteWrite]:
        conn = self._conn()
        clocks: dict[str, datetime] = getattr(_local, "write_now", None) or {}
        _local.write_now = clocks
        if conn.in_transaction:
            # Nested inside a write on this thread: a savepoint, as psycopg nests one,
            # stamped with the enclosing transaction's time (Postgres' now() is one per
            # transaction).
            conn.execute("SAVEPOINT fg_nested")
            try:
                yield SqliteWrite(conn, clocks.get(self.path) or utcnow())
            except BaseException:
                conn.execute("ROLLBACK TO fg_nested")
                conn.execute("RELEASE fg_nested")
                raise
            conn.execute("RELEASE fg_nested")
            return
        conn.execute("BEGIN IMMEDIATE")
        clocks[self.path] = now = utcnow()
        try:
            # Under the write lock a migration also takes, so the level can't move before
            # this write commits.
            _check_level(conn)
            yield SqliteWrite(conn, now)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            clocks.pop(self.path, None)

    def is_retryable(self, exc: BaseException) -> bool:
        return _retryable(exc)

    def mark_surfaced(self, memory_ids: list[str]) -> None:
        if not memory_ids:
            return
        # Bookkeeping must never make a read wait: if a writer holds the lock, skip
        # this stamp (Postgres skips rows a writer holds). At most daily per row.
        conn = self._conn()
        if conn.in_transaction:
            return
        conn.execute("PRAGMA busy_timeout = 0")
        try:
            now = utcnow()
            conn.execute("BEGIN IMMEDIATE")
            try:
                if _newer_level(conn) is not None:  # upgraded since the read: stamp nothing
                    conn.execute("ROLLBACK")
                    return
                conn.execute(
                    "UPDATE fg_memories SET last_surfaced_at = :now "
                    "WHERE id IN (SELECT value FROM json_each(:ids)) "
                    "AND (last_surfaced_at IS NULL OR last_surfaced_at < :day)",
                    params({"now": now, "ids": memory_ids, "day": now - timedelta(days=1)}))
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        except sqlite3.OperationalError as e:
            if not _retryable(e):
                raise
        finally:
            conn.execute(f"PRAGMA busy_timeout = {int(self._settings.lock_timeout_ms)}")

    def renew_leases(self, agent: str, *, min_interval_seconds: int = 60) -> int:
        if not agent:
            return 0
        conn = self._conn()
        if conn.in_transaction:
            return 0
        conn.execute("PRAGMA busy_timeout = 0")
        try:
            conn.execute("BEGIN IMMEDIATE")
            now = utcnow()
            cutoff = now - timedelta(seconds=max(0, int(min_interval_seconds)))
            try:
                if _newer_level(conn) is not None:
                    conn.execute("ROLLBACK")
                    return 0
                due = conn.execute(
                    "SELECT b.project_id, b.item_no, b.lease_ttl_seconds "
                    "FROM fg_board b JOIN fg_projects p ON p.id = b.project_id "
                    "WHERE b.holder = :agent AND p.archived_at IS NULL "
                    "AND b.lease_expires_at > :now "
                    "AND (b.heartbeat_at IS NULL OR b.heartbeat_at <= :cutoff) "
                    "ORDER BY b.project_id, b.item_no",
                    params({"agent": agent, "now": now, "cutoff": cutoff}),
                ).fetchall()
                updated = 0
                for row in due:
                    ttl = int(row["lease_ttl_seconds"] or 1800)
                    cur = conn.execute(
                        "UPDATE fg_board SET heartbeat_at = :now, lease_expires_at = :exp "
                        "WHERE project_id = :p AND item_no = :n AND holder = :agent "
                        "AND lease_expires_at > :now",
                        params({
                            "now": now,
                            "exp": now + timedelta(seconds=ttl),
                            "p": row["project_id"],
                            "n": row["item_no"],
                            "agent": agent,
                        }),
                    )
                    updated += cur.rowcount
                conn.execute("COMMIT")
                return updated
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        except sqlite3.OperationalError as e:
            if not _retryable(e):
                raise
            return 0
        finally:
            conn.execute(f"PRAGMA busy_timeout = {int(self._settings.lock_timeout_ms)}")
