"""What a client's hook prints: the pack an agent gets as its session starts. Bounded in
bytes of UTF-8, because that is what the clients keep of a hook's output
(``pack.SESSION_MAX_BYTES``)."""

from __future__ import annotations

from .. import names
from ..models import ContextPack
from .render import (
    PROVENANCE_LEGEND,
    agent_label,
    bounded_join,
    clip,
    clip_bytes,
    one_line,
    rules_in_force,
    type_facts,
)

# A folder or file a session line names (Windows allows 32,767-character paths).
SESSION_PATH_BYTES = 300


# Why a session-start pack arrives now, by the client's SessionStart source.
_SESSION_WHEN = {
    "startup": "at the start of this session",
    "resume": "as this session resumed",
    "clear": "again after /clear",
    "compact": "again after the conversation was compacted",
    "fork": "for this forked session",
}


def _when(source: str | None) -> str:
    return _SESSION_WHEN.get(source or "", _SESSION_WHEN["startup"])


def _through(server: str | None) -> str:
    """The MCP server whose tools reach this memory, said when it isn't the default name
    (installed beside another server of that name, e.g. a hosted one)."""
    clean = one_line(server) if server else ""
    if not clean or clean == names.APP:
        return ""
    return f", through the MCP server named {clip_bytes(clean, 64)}"


def session_opening(project: str, bound_by: str, source: str | None,
                    server: str | None = None, *, agent: str | None = None,
                    niche: str | None = None) -> str:
    """The first line of a session-start pack: whose memory, why it is here, and the call
    that brings the rest. It starts with a letter: a client reads output starting with
    ``{`` or ``[`` as JSON and drops it when it doesn't parse. ``bound_by`` is a path or
    a setting's name, shown within ``SESSION_PATH_BYTES``."""
    bound_by = clip_bytes(bound_by, SESSION_PATH_BYTES)
    niche = one_line(niche) if niche and niche.strip() else None
    who = f", agent {agent_label(agent)}" if agent_label(agent) else ""
    if niche:
        area = clip_bytes(niche, 128)
        return (f"Memory ({names.APP}{_through(server)}{who}) for project {project}, area {area}, "
                f"bound by {bound_by}, loaded {_when(source)}. These are the rules in force for "
                f"the project and the area {area}. context() and remember() default "
                f'to the area {area} (pass area="/" for the whole project, or '
                f'context(project="{project}", area=<path>, hint=<your task>) for another '
                "area's rules, recent records and matches).")
    return (f"Memory ({names.APP}{_through(server)}{who}) for project {project}, bound by "
            f"{bound_by}, loaded "
            f"{_when(source)}. These are the project's rules in force. Before you write, "
            f'plan or decide in an area, call context(project="{project}", area=<path>, '
            "hint=<your task>) for that area's own rules, recent records and matches.")


def session_unbound(folder: str, source: str | None, *, rules: bool = True,
                    server: str | None = None, agent: str | None = None) -> str:
    """The first line for a folder bound to no project; with ``rules=False`` the whole
    answer (the user has no global rules to load either)."""
    folder = clip_bytes(folder, SESSION_PATH_BYTES)
    bits = [b for b in (_through(server)[2:] if _through(server) else None,
                        f"agent {agent_label(agent)}" if agent_label(agent) else None) if b]
    via = f" ({', '.join(bits)})" if bits else ""
    first = (f"No {names.APP} memory project is bound to {folder}{via}: `{names.APP} bind "
             f"<project>` binds it (or {names.PROJECT_ENV}, set when running "
             f"`{names.APP} install`, pins one project for every folder)")
    if not rules:
        return f"{first}; the user has no cross-project rules in force yet."
    return (f"{first}. What follows, loaded {_when(source)}, is the user's cross-project "
            "memory (project global): its rules apply in every project.")


def session(pack: ContextPack, opening: str) -> str:
    """A session-start pack: the rules in force and the pointers to everything else, in the
    order and words of ``context`` (``pack.fit_session`` fits it to a hook's limit)."""
    out = [opening]
    if pack.pinned:
        out.append(PROVENANCE_LEGEND)
    unnamed = pack.meta.unnamed + pack.meta.unnamed_global
    out += rules_in_force(pack, rest=(
        f'{unnamed} more apply: call context(project="{pack.scope.project}") before you start.'))
    if pack.catalog.hints:
        out += ["", "Notes:"] + [f"- {h}" for h in pack.catalog.hints]
    if pack.catalog.niches:
        out += ["", "Areas here (live entries): " + bounded_join(
            [f"{n.slug} ({n.memories:,})" for n in pack.catalog.niches], ", ")]
    if pack.catalog.types:
        out += ["", "Types (kind, key, live entries; context() says what belongs in each): "
                + bounded_join([type_facts(t) for t in pack.catalog.types], "; ")]
    return "\n".join(out)


def session_cut(text: str, project: str | None, max_bytes: int) -> str:
    """``text`` cut at a line so that it and the line saying so fit ``max_bytes`` of
    UTF-8. The first line (what this is, starting with a letter) is always kept, clipped
    if it must be. ``project`` names where the rest is; None when the text isn't a
    project's pack."""
    where = f'context(project="{clip(project, 80)}")' if project else "context()"
    closing = (f"(cut here to fit what a session-start hook may print; {where} shows the "
               "rest, every rule in force named)")
    room = max_bytes - len(closing.encode("utf-8")) - 1
    first, *rest = text.split("\n")
    kept = [clip_bytes(first, max(room - 1, 1))]
    room -= len(kept[0].encode("utf-8")) + 1
    for line in rest:
        room -= len(line.encode("utf-8")) + 1
        if room < 0:
            break
        kept.append(line)
    return "\n".join([*kept, closing])
