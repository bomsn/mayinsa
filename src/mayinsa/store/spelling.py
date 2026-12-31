"""A question written once, for both stores.

The text is what Postgres and SQLite share: named markers (``:project``, letters and "_"
only), times passed in from Python, no casts. A store brings the few things the two spell
differently. What builds on this package speaks to a store in these words as well.
"""

from __future__ import annotations

from typing import Any

from .base import Row


class Spelling:
    """``_one`` and ``_all`` run a store's own dialect; the rest runs the shared text."""

    # Locks on the rows of the table called ``t``, for the end of a question. SQLite holds
    # its one write lock from the first statement of a write, so it needs none.
    to_change = ""
    to_refer = ""  # the row stays as it is for others who read it, and is not removed
    if_free = ""  # leaves out the rows another write holds

    def ask(self, sql: str, values: dict[str, Any]) -> list[Row]:
        """The rows that answer it."""
        return self._all(self._said(sql), values)

    def ask_one(self, sql: str, values: dict[str, Any]) -> Row | None:
        return self._one(self._said(sql), values)

    def tell(self, sql: str, values: dict[str, Any]) -> int:
        """One statement that writes. Returns how many rows it wrote."""
        raise NotImplementedError

    def add_row(self, table: str, row: Row) -> None:
        self.tell(f"INSERT INTO {table} ({', '.join(row)}) "
                  f"VALUES ({', '.join(f':{column}' for column in row)})", row)

    def one_at_a_time(self, what: int, where: str) -> None:
        """Until this ends nobody else does ``what`` there (the id of a project or a
        workspace): for a rule that counts rows no lock can hold, because they aren't there
        yet. Each use has a number of its own."""
        raise NotImplementedError

    def among(self, column: str, name: str) -> str:
        """``column`` is one of the list named ``name``."""
        raise NotImplementedError

    def has(self, column: str, name: str) -> str:
        """``column`` has the text named ``name`` in it, in capitals or not."""
        raise NotImplementedError

    def worth(self) -> str:
        """What the scores of the memory ``m`` come to (kinds.roi), null without them."""
        return self._score(None)

    def as_json(self, value: Any) -> Any:
        """A list or a dict as a column keeps it."""
        raise NotImplementedError

    def _said(self, sql: str) -> str:
        """The shared text in this store's markers."""
        raise NotImplementedError
