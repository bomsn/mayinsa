"""Flat facade over the core. Interfaces import from here so they stay logic-free."""

from __future__ import annotations

from .agent_keys import (
    create_key as create_agent_key,
    list_keys as list_agent_keys,
    revoke_key as revoke_agent_key,
)
from .changing import update
from .area_changes import add as add_area, change as change_area
from .checks import due as due_checks
from .forgetting import forget
from .in_force import room as rule_room
from .items import get as get_items, list_items, rank, search
from .batch import remember_many
from .memories import remember
from .proposals import proposals
from .reinstate import reinstate
from .surfacing import context, preview, session
from .taxonomy import (
    create_niche,
    create_project,
    create_type,
    find_project,
    list_niches,
    list_projects,
    list_types,
)
from .workspaces import provision_workspace

__all__ = [
    "rule_room",
    "create_agent_key", "list_agent_keys", "revoke_agent_key",
    "context",
    "preview",
    "session",
    "list_items",
    "rank",
    "search",
    "get_items",
    "remember",
    "remember_many",
    "update",
    "forget",
    "reinstate",
    "proposals",
    "add_area",
    "change_area",
    "due_checks",
    "create_project",
    "find_project",
    "create_niche",
    "create_type",
    "list_projects",
    "list_niches",
    "list_types",
    "provision_workspace",
]
