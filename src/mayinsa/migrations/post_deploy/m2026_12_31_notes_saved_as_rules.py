"""What was saved as a "rule" becomes one.

A save that named a type its project didn't have made a note type of that name, "rule"
included. What a person asked for there was stored and found, but in force for nobody.

Only a type nobody described is one that a save made. A note type "rule" with a title or a
description of its own was meant as it is.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

ID = "2026_12_31_notes_saved_as_rules"
TITLE = "What was saved as a rule becomes one"
DIALECTS = ("postgres", "sqlite")
REPAIRS_EXPORTS = False  # a file from before it is repaired on its way in: ``on_import``

_MADE_BY_A_SAVE = "slug = 'rule' AND kind = 'note' AND title IS NULL AND description IS NULL"
_AS_A_RULE = {"kind": "rule", "surfacing_policy": "always", "merge_mode": "canonical"}


def precondition(ctx) -> None:
    return None


def forward(ctx) -> str:
    # what an app thought of itself waits for the person's yes, as with every rule
    saved = ctx.execute(
        "UPDATE fg_memories SET status = CASE WHEN origin = 'agent' THEN 'proposed' ELSE 'active' END "
        f"WHERE status IS NULL AND type_id IN (SELECT id FROM fg_types WHERE {_MADE_BY_A_SAVE})")
    values = ", ".join(f"{name} = '{value}'" for name, value in _AS_A_RULE.items())
    types = ctx.execute(f"UPDATE fg_types SET {values} WHERE {_MADE_BY_A_SAVE}")
    return f"{types} type(s) with {saved} version(s) became rules"


def verify(ctx) -> None:
    left = ctx.fetch_one(
        "SELECT (SELECT count(*) FROM fg_types WHERE " + _MADE_BY_A_SAVE + ") AS types, "
        "(SELECT count(*) FROM fg_memories m JOIN fg_types t ON t.id = m.type_id "
        "WHERE t.slug = 'rule' AND t.kind = 'rule' AND m.status IS NULL) AS versions")
    if left["types"] or left["versions"]:
        raise RuntimeError(f"{left['types']} type(s) and {left['versions']} version(s) are still notes")


def on_import(types: dict[str, dict[str, Any]], versions: Iterable[dict[str, Any]]) -> None:
    """The same for one project of a file whose store had not had this step."""
    made = types.get("rule")
    if not made or made["kind"] != "note" or made["title"] or made["description"]:
        return
    made.update(_AS_A_RULE)
    for version in versions:
        if version["type"] == "rule":
            version["status"] = "proposed" if version["origin"] == "agent" else "active"
