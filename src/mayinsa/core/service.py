"""Flat facade over the core. Interfaces import from here so they stay logic-free."""

from __future__ import annotations

from .agent_keys import (
    create_key as create_agent_key,
    list_keys as list_agent_keys,
    revoke_key as revoke_agent_key,
)
from .board import (
    add_note as board_note,
    claim as board_claim,
    counts as board_counts,
    overview as board_overview,
    release as board_release,
    set_stage as board_stage,
    show as board_show,
)
from .gtm import log_entry
from .items import get as get_items, list_items, rank, search
from .browser import (
    browse,
    connections,
    create_library_project,
    get_item,
    get_memory,
    history,
    in_dashboard_words,
    open_item,
    revoke_connection,
    workspace_usage,
)
from .memories import forget, remember, remember_many, update
from .notes import (
    ack as handoff_ack,
    counts as handoff_counts,
    list_notes as handoff_list,
    overview as handoff_overview,
    send as handoff_send,
)
from .proposals import proposal_counts, proposals
from .recall import find_claims, recall
from .surfacing import context, coordination_check, session
from .taxonomy import (
    create_niche,
    create_project,
    create_type,
    find_project,
    list_niches,
    list_projects,
    list_types,
    provision_workspace,
)

__all__ = [
    "create_agent_key", "list_agent_keys", "revoke_agent_key",
    "board_show", "board_overview", "board_claim", "board_stage", "board_release",
    "board_note", "board_counts",
    "handoff_send", "handoff_list", "handoff_overview", "handoff_ack", "handoff_counts",
    "browse", "get_memory", "get_item", "open_item", "history", "connections", "revoke_connection",
    "create_library_project", "in_dashboard_words", "workspace_usage",
    "context",
    "coordination_check",
    "session",
    "list_items",
    "rank",
    "search",
    "get_items",
    "remember",
    "remember_many",
    "update",
    "forget",
    "proposals",
    "proposal_counts",
    "recall",
    "find_claims",
    "log_entry",
    "create_project",
    "find_project",
    "create_niche",
    "create_type",
    "list_projects",
    "list_niches",
    "list_types",
    "provision_workspace",
]
