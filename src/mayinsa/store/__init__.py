"""Storage backends behind one protocol (see base.py). The core asks ``get_store()``
for the configured store and never imports a driver itself: ``DATABASE_URL`` names
either a Postgres server or a SQLite file (``sqlite:///<path>``)."""

from __future__ import annotations

from ..config import get_settings
from .base import ItemScope, ReadTx, Row, ScoredId, Store, WriteTx

__all__ = ["ItemScope", "ReadTx", "Row", "ScoredId", "Store", "WriteTx", "get_store",
           "sqlite_path"]


def sqlite_path(database_url: str) -> str | None:
    """The SQLite file ``database_url`` names, or None for a Postgres URL."""
    from .sqlite import path_of

    return path_of(database_url)


def get_store() -> Store:
    settings = get_settings()
    path = sqlite_path(settings.database_url)
    if path is not None:
        from .sqlite import SQLiteStore

        return SQLiteStore(settings, path)
    from .. import extras

    extras.need("psycopg", extras.POSTGRES, "a Postgres store")
    from .postgres import PostgresStore

    return PostgresStore(settings)
