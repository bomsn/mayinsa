"""What a save or a change answers, in the text agents read and in the commands a person types."""

from __future__ import annotations

from .. import names
from ..models_writes import RememberResult
from .render import clip, provenance

_SHOWN = 200  # characters of another item's text


def _similar(r: RememberResult, target: str, flag: str, *, cli: bool) -> list[str]:
    head = (f"similar items (if one says the same, merge: `{names.APP} update \"{r.item}\" "
            f"{flag}--merged-into \"<that item>\"`):" if cli else
            f'similar items (if one says the same, merge: update(item="{r.item}", '
            f'{target}merged_into="<that item>")):')
    lines = []
    for s in r.similar:
        tag = provenance(s.origin, s.saved_at, s.client, s.agent)
        lines.append(f"  {s.item} ({s.similarity:.2f}): {clip(s.summary, _SHOWN)}"
                     + (f" {tag}" if tag else ""))
    return [head, *lines]


def _notes(r: RememberResult, flag: str, *, cli: bool) -> list[str]:
    if not r.note:
        return []
    if not cli:
        return [f"note: {r.note}"]
    # quoted for every shell a person pastes into: bash and PowerShell read an unquoted
    # #1 as a comment, and bash an unquoted <...> as a redirection
    words = {"no_reason": (f"no reason saved: if you have one, add it with `{names.APP} "
                           f"update \"{r.item}\" {flag}--body \"<the reason>\"`")}
    return ["note: " + "; ".join(words.get(n.code, n.text) if n.code else n.text
                                 for n in r.notes)]


def remembered(r: RememberResult, project: str | None = None, *, cli: bool = False,
               among: bool = False) -> str:
    """A write's answer. ``cli``: the follow-ups as commands a person types, not as the
    tool calls an agent makes (each note says itself by its code). ``among``: one of several,
    whose answer says at its end what holds for all of them."""
    if r.status.value == "rejected":
        return f"rejected: {r.reason}"
    out = [f"{r.status.value} {r.item}"]
    if r.followed_to:
        out.append(f"(followed to {r.followed_to}: what you named was merged into it or has a "
                   "newer version)")
    if r.replaced:
        out.append(f"replaced {r.replaced}")
    if r.moved_from_niche:
        out.append(f"moved from area {r.moved_from_niche}")
    target = f'project="{project}", ' if project else ""
    flag = f"--project {project} " if project else ""
    out += _notes(r, flag, cli=cli)
    if r.similar:
        out += _similar(r, target, flag, cli=cli)
    out += [line for section in r.sections if not (among and section.once) for line in section.lines]
    return "\n".join(out)


def remembered_many(results: list[RememberResult], project: str | None = None) -> str:
    counts: dict[str, int] = {}
    for r in results:
        counts[r.status.value] = counts.get(r.status.value, 0) + 1
    head = f"{len(results)} entries: " + ", ".join(f"{n} {s}" for s, n in counts.items())
    lines = [head]
    for i, r in enumerate(results, 1):
        body = remembered(r, project, among=True).replace("\n", "\n   ")
        lines.append(f"{i}. {body}")
    for_all = (line for r in results for section in r.sections if section.once
               for line in section.lines)
    return "\n".join([*lines, *dict.fromkeys(for_all)])
