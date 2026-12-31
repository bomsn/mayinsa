"""Typed errors for the core. Interfaces map these to their transport's error shape."""

from __future__ import annotations


class MemError(Exception):
    """Base class for all core errors."""


class NotFound(MemError):
    """A referenced project, area, type or memory does not exist."""


class Rejected(MemError):
    """A write failed the hygiene gate. ``reason`` is machine-readable + safe to show."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class InvalidInput(MemError):
    """Caller supplied invalid arguments (bad policy, missing scope, etc.)."""


class ServerOnly(MemError):
    """A server feature (accounts, OAuth, embeddings) asked of a store that
    doesn't serve it: they need Postgres, and DATABASE_URL names a SQLite file."""


class SchemaTooNew(MemError):
    """The store was migrated by a newer release than this one. Local clients share one
    file and upgrade one at a time, so an older one refuses to read or write it rather
    than misread what the newer schema means."""


class SchemaUnknown(MemError):
    """The store's schema did not begin with this package's first file, so nothing here can
    bring it up to date."""


class Conflict(MemError):
    """A concurrent write changed the target first. Nothing was saved; re-read and retry."""


class EmailNotVerified(MemError):
    """Account exists and credentials matched, but its email address has not been verified."""
