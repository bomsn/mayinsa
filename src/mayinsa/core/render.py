"""Compact text: how every read and write result reads to an agent.

Agents get plain lines, not JSON: a pack in JSON is mostly key names, quotes and
indentation and Claude Code shows the model only
structured content when a result carries both, so text is the one form MCP sends.
Programs (HTTP) keep the structured models; both carry the same selection, because the
budgets are measured on this rendering (``budget``, ``items``).

Pure and deterministic: every store yields the identical text from the same rows.
Lines are labelled rather than bare columns (bare delimited rows read worst in format
studies): ``#142 idea open @gtm/reddit i4 e2 c3 41d: summary``, where ``@`` marks a
niche and ``i/e/c`` impact, effort and confidence. Every line an agent reads ends with
its provenance, ``[user 2026-10-03 via claude-code]``, so it can weigh what it reads: an
agent's inference is a lead to check, not a fact.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any

from .. import names
from ..models import (
    ContextPack,
    DigestBlock,
    GetResult,
    ItemDetail,
    ItemPage,
    MemoryItem,
    RankPage,
    RuleTitle,
    SearchResult,
)
from ..models_proposals import ProposalItem, ProposalsAreaGroup, ProposalsDigest
from . import kinds

ITEM_FORMAT = "#item type status @area scores age: summary [extras] [origin date via client]"
# Origin is what the writer declared (the server sets import and system); the words say how far
# to trust each. A page's format line shows where the tag is already.
_ORIGINS = ("user = recorded as the user's instruction; agent = an agent's inference, a lead "
            "to check; import = loaded from an earlier system; system = set by the server.")
PROVENANCE_LEGEND = f"Each line ends [origin date via client]: {_ORIGINS}"
ORIGIN_LEGEND = f"Origin: {_ORIGINS}"
# Two rules can contradict each other without anybody having noticed. Every app then decides
# alike, and the person hears of it.
IF_THEY_DISAGREE = "If two disagree, the narrower area's holds, else the newer; tell the user"
WHY = "+why = its reason is in get(#n): read it before you go against the rule"
_CLIENT_CHARS = 32
# The clients that are the user's own sign-ins. A caller's own name can't claim one.
DASHBOARD_CLIENT = "dashboard"
CLI_CLIENT = "cli"
_RESERVED_CLIENTS = frozenset({DASHBOARD_CLIENT, CLI_CLIENT})


# What ``provenance`` writes: an origin, a date, an agent handle, a client, any left out.
# A handle is only matched after a date or before ``via``, so ordinary prose like
# "[user guide]" or "Ship [agent 2] first." is never altered.
_ORIGIN = r"(?:user[-_]verified|user|agent|import|system)"
_DATE = r"\d{4}-\d{2}-\d{2}"
_HANDLE = r"[a-z0-9][a-z0-9._-]*"
_VIA = r"via\s+[^\s\[\]]+"
_TAG_GRAMMAR = re.compile(
    rf"\s*(?:{_ORIGIN}(?:\s+{_DATE}(?:\s+{_HANDLE})?(?:\s+{_VIA})?"
    rf"|\s+(?:{_HANDLE}\s+)?{_VIA})?"
    rf"|{_DATE}(?:\s+{_HANDLE})?(?:\s+{_VIA})?|{_VIA})\s*", re.IGNORECASE)
_BRACKETED = re.compile(r"\[([^\[\]]*)\]")


def _is_invisible(char: str) -> bool:
    """Format controls (Cf), C0/C1 control characters (Cc), plus invisible combining
    joiners/variation selectors (Mn) that render invisibly yet would break forged-tag matching."""
    code = ord(char)
    return (unicodedata.category(char) in ("Cf", "Cc")
            or code == 0x034F
            or 0xFE00 <= code <= 0xFE0F
            or 0xE0100 <= code <= 0xE01EF)


def _no_forged_tag(match: re.Match) -> str:
    """A bracketed span of stored text that reads as a provenance tag, in parentheses.
    Invisible format characters and joiners don't hide one."""
    inner = "".join(c for c in match.group(1) if not _is_invisible(c))
    return f"({inner})" if _TAG_GRAMMAR.fullmatch(inner) else match.group(0)


def one_line(text: str) -> str:
    """The text on one line: its line breaks become " / ", so it can't start a line of
    its own in a read, and a span in it written like a provenance tag reads in
    parentheses, so it can't pass for the line's real tag (always the last thing)."""
    flat = " / ".join(part.strip() for part in text.splitlines() if part.strip())
    return _BRACKETED.sub(_no_forged_tag, flat)


def clip(text: str, limit: int) -> str:
    """One line of at most ``limit`` characters, cut on a word boundary and marked."""
    flat = one_line(text)
    if len(flat) <= limit:
        return flat
    cut = flat[:limit - 1]
    space = cut.rfind(" ")
    if space >= limit * 0.6:  # a long unbroken token (a URL) is cut where it stands
        cut = cut[:space]
    return cut.rstrip(" ,;:.-/") + "…"


def _n(value: int) -> str:
    return f"{value:,}"


def day(at: datetime) -> str:
    """A stored time as an ISO date in UTC: the same text from every store and server
    clock (a naive time is a store's UTC), and unambiguous when a pack is cached."""
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return at.astimezone(timezone.utc).date().isoformat()


def client_label(client: str | None) -> str | None:
    """The short name of the client a version came through: a connector's registered
    name ("Claude") or the first product of a User-Agent ("claude-code/2.0 (cli)").
    Reduced to ASCII letters, digits and ``.-_``: the name comes from the client, so it
    must not be able to close the tag or add words to a line."""
    if not client or not client.strip():
        return None
    first, _, rest = client.strip().partition(" (")
    label = _label(first.split("/", 1)[0])
    if not label and rest:  # a name in another script: the registration id still names it
        label = _label(rest.split(")", 1)[0])
    return label


def _label(text: str) -> str | None:
    label = re.sub(r"[^a-z0-9._]+", "-", text.strip().lower()).strip("-._")
    return label[:_CLIENT_CHARS].strip("-._") or None


def external_client(client: str | None) -> str | None:
    """A client name that came from outside (a User-Agent, a connector's registered
    name): kept as given, unless it would read as the person's own hand (the
    browser or the CLI), which only those interfaces may record."""
    if client_label(client) in _RESERVED_CLIENTS:
        return f"client-{client.strip()}"
    return client


_AGENT_CHARS = 64


def agent_label(agent: str | None) -> str | None:
    """The short handle of the named agent that wrote a version (already a canonical slug
    on write; sanitized defensively here so nothing stored can close a tag or add words)."""
    if not agent or not agent.strip():
        return None
    label = re.sub(r"[^a-z0-9._-]+", "-", agent.strip().lower()).strip("-._")
    return label[:_AGENT_CHARS].strip("-._") or None


def provenance(origin: str | None, saved_at: datetime | None, client: str | None,
               agent: str | None = None) -> str:
    """``[agent 2026-12-06 support-bot via claude-code]``: who declared this version, when
    it was saved, which named agent wrote it (when set), through which client; parts not
    known are left out."""
    parts = [origin.replace("_", "-") if origin else None,
             day(saved_at) if saved_at else None,
             agent_label(agent)]
    label = client_label(client)
    if label:
        parts.append(f"via {label}")
    parts = [x for x in parts if x]
    return f"[{' '.join(parts)}]" if parts else ""


# --------------------------------------------------------------------------- pack


def pack_line(item: MemoryItem, *, show_type: bool = True, rule: bool = False) -> str:
    """A rule, record or match in a pack: ``#12 brand-voice @gtm/reddit: text +why
    [user 2026-10-03 via claude-code]``. Global rows are named ``global#n``; their area
    is the project itself, so it isn't shown. A stored body is marked: a rule's body is
    its reason (``+why``), anything else's its detail (``+body``); get() returns it."""
    head = item.item or item.id
    if show_type:
        head += f" {item.type}"
    if item.niche and item.niche != "global":
        head += f" @{item.niche}"
    line = f"{head}: {clip(item.text, 100_000)}"
    if item.body_chars:
        line += " +why" if rule else " +body"
    tag = provenance(item.origin, item.saved_at, item.client, item.agent)
    return f"{line} {tag}" if tag else line


REFERENCES_HEADER = "See also:"


def matches_header(hint: str | None) -> str:
    return f'Matches for "{clip(hint or "", 80)}":'


def digest_header(block: DigestBlock) -> str:
    return f"Recent {block.type} ({block.n} of {_n(block.total)}):"


def rule_title(item: MemoryItem, limit: int) -> RuleTitle:
    """What names a rule without room for its text: the title its writer gave it, else the
    text's first words. Never one made up here."""
    return RuleTitle(item=item.item or item.id, id=item.id,
                     title=clip(item.title or item.text, limit))


def title_line(rule: RuleTitle) -> str:
    """A title carries no provenance: it points at a rule, and ``get`` shows whose it is."""
    return f"{rule.item}: {rule.title}"


def rules_in_force(pack: ContextPack, *, rest: str) -> list[str]:
    """The rules shown in full, then every other one in force by its title; ``rest`` says how
    to reach those without room even for that."""
    out: list[str] = []
    titles = pack.titles
    if pack.pinned:
        more = f"; {len(titles)} more by title below" if titles else ""
        know = [IF_THEY_DISAGREE] * (len(pack.pinned) > 1) + [WHY] * any(i.body_chars for i in pack.pinned)
        out += ["", ". ".join([f"Rules in force ({len(pack.pinned)} shown{more})", *know]) + ":"]
        out += [pack_line(i, rule=True) for i in pack.pinned]
    if titles:
        out += ["", f"Also in force, by title ({len(titles)}). Before you start, read the ones "
                    f'that touch your task: get(items=["{titles[0].item}"], '
                    f'project="{pack.scope.project}"):']
        out += [title_line(t) for t in titles]
    if pack.meta.unnamed or pack.meta.unnamed_global:
        out.append(rest)
    return out


def _unnamed(pack: ContextPack) -> str:
    """The rules a rulebook this large leaves out: how many, and the calls that list them (a
    project's list never shows the global ones)."""
    meta, project = pack.meta, pack.scope.project
    more = [f'{n} more of {whose} apply and are not named here: list(project="{slug}", '
            'kind="rule") shows them'
            for n, whose, slug in ((meta.unnamed, "this project's rules", project),
                                   (meta.unnamed_global, "the global rules", "global")) if n]
    return ". ".join(more) + ". There are too many rules here: tell the user."


def context(pack: ContextPack) -> str:
    scope = pack.scope
    title = f"{scope.project}" + (f" / {scope.niche}" if scope.niche else "")
    if scope.type:
        title += f" (type {scope.type})"
    if pack.meta.hint:
        title += f' (hint "{clip(pack.meta.hint, 80)}")'
    out = [f"Memory pack: {title}"]
    if any((pack.pinned, pack.digests, pack.matches, pack.references, pack.sections)):
        out.append(PROVENANCE_LEGEND)

    out += rules_in_force(pack, rest=_unnamed(pack))
    for section in pack.sections:
        out += ["", *section.lines] if section.lines else []
    if notes := [*(s.hint for s in pack.sections if s.hint), *pack.catalog.hints]:
        out += ["", "Notes:"] + [f"- {n}" for n in notes]
    for block in pack.digests:
        out += ["", digest_header(block)] + [pack_line(i, show_type=False) for i in block.items]
    if pack.matches:
        out += ["", matches_header(pack.meta.hint)] + [pack_line(i) for i in pack.matches]
    if pack.references:
        out += ["", REFERENCES_HEADER] + [pack_line(i) for i in pack.references]
    if pack.catalog.niches:
        out += ["", "Areas here (live entries): " + ", ".join(
            f"{n.slug} ({_n(n.memories)})" for n in pack.catalog.niches)]
    if pack.catalog.types:
        out += ["", "Types (kind, key, live entries: what belongs there):"]
        out += [_type_line(t) for t in pack.catalog.types]
    return "\n".join(out)


def type_facts(t) -> str:
    facts = [kinds.said(t.kind) or t.policy]
    if t.keys:
        facts.append("key " + "+".join(t.keys))
    facts.append(_n(t.count))
    return f"{t.slug} ({', '.join(facts)})"


def _type_line(t) -> str:
    return type_facts(t) + (f": {t.description}" if t.description else "")


# The catalog lines of a session pack stop at this many bytes of entries each (their label
# and the count of the rest come on top) and say how many more
# there are: a project with hundreds of types must not take the rules' room.
SESSION_LIST_BYTES = 1_000


def clip_bytes(text: str, limit: int) -> str:
    """``text`` in at most ``limit`` bytes of UTF-8, ending ``…`` when cut (never inside
    a character)."""
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    return data[:max(0, limit - 3)].decode("utf-8", "ignore") + "…"


def bounded_join(parts: list[str], separator: str) -> str:
    """``parts`` joined within ``SESSION_LIST_BYTES``, then how many more."""
    kept, used = [], 0
    for part in parts:
        size = len(part.encode("utf-8")) + len(separator)
        if kept and used + size > SESSION_LIST_BYTES:
            return separator.join(kept) + f"{separator}and {len(parts) - len(kept)} more"
        kept.append(part)
        used += size
    return separator.join(kept)


# --------------------------------------------------------------------------- items


def scores(fields: dict[str, Any], roi: float | None, *, show_roi: bool) -> str:
    parts = [f"{name[0]}{fields[name]}" for name in kinds.ROI_FIELDS
             if isinstance(fields.get(name), int)]
    parts += [f"{k}={v}" for k, v in sorted(fields.items())
              if k not in kinds.ROI_FIELDS and k != "scored_at"]
    if show_roi and roi is not None:
        parts.append(f"roi {round(roi, 2):g}")
    return " ".join(parts)


def _page_head(page: ItemPage, what: str) -> list[str]:
    more = f", next page: pass cursor=\"{page.next_cursor}\"" if page.next_cursor else ""
    out = [f"{what}: {_n(page.total)} in all, {_n(page.returned)} on this page{more}"]
    if isinstance(page, RankPage):
        by = "ROI (impact x confidence / effort)" if page.by == "roi" else page.by
        stale = f", {page.stale_scores} scored over 30 days ago" if page.stale_scores else ""
        out.append(f"Ranked by {by}: {page.scored} scored, then {page.unscored} unscored{stale}.")
    if page.groups:
        out.append("Groups: " + ", ".join(f"{g} {_n(n)}" for g, n in page.groups.items()))
    if page.note:
        out.append(page.note)
    out.append(f"Each line: {ITEM_FORMAT}")
    out.append(ORIGIN_LEGEND)
    return out


def page(result: ItemPage) -> str:
    what = f"Items in {result.project}"
    return "\n".join(_page_head(result, what) + [""] + list(result.items))


def search(result: SearchResult) -> str:
    more = " (more match; narrow the query or raise limit)" if result.more else ""
    head = [f'Search "{result.query}" in {result.project}: {result.returned} match(es){more}']
    if result.items:
        head += [f"Each line: {ITEM_FORMAT}", ORIGIN_LEGEND]
    return "\n".join(head + [""] + list(result.items) if result.items else head)


def _history_more(d: ItemDetail) -> str:
    if not d.history_omitted:
        return ""
    return (f"; {_n(d.history_omitted)} older version(s) not shown, read them with "
            f'get(items=["{d.item}"], project="{d.project}", history=true, '
            f'cursor="{d.history_cursor}")')


def _detail(d: ItemDetail) -> list[str]:
    where = f" @{d.niche}" if d.niche else ""
    status = f" {kinds.said(d.status)}" if d.status else ""
    out = [f"{d.item} {d.type} ({kinds.said(d.kind)}){status}{where} in {d.project}"]
    if d.continued:  # its text came with the first answer; this one carries history only
        if not d.history:
            return out + ["History, continued: no older versions."]
        out.append(f"History, continued (oldest first, older than the answer before"
                   f"{_history_more(d)}):")
        return out + _history_lines(d)
    if d.followed_to:
        out.append("(followed: what you named was merged into this item or has a newer version)")
    if d.title:
        out.append(f"Title: {clip(d.title, 1_000)}")
    out.append(f"Summary: {clip(d.summary, 1_000_000)}")  # one line, as everywhere
    sc = scores(d.fields, d.roi, show_roi=True)
    if sc:
        out.append(f"Fields: {sc}")
    out += [said for given, said in (
        (d.key, f"Key: {d.key} (a later write with this key replaces it)"),
        (d.external_id, f"External id: {d.external_id}"),
        (d.check_on, f"Check again on: {d.check_on}")) if given]
    if d.metadata:
        out.append("Metadata: " + json.dumps(d.metadata, ensure_ascii=False, sort_keys=True,
                                             separators=(", ", ": ")))
    label = client_label(d.client)
    handle = agent_label(d.agent)
    who = ", ".join(x for x in (d.origin and f"origin {d.origin}",
                                handle and f"agent {handle}",
                                label and f"via {label}") if x)
    out.append(f"Saved {day(d.created_at)}, this version {day(d.updated_at)} "
               f"({d.versions} version(s)), last touched {day(d.touched_at)}"
               + (f"; {who}" if who else ""))
    if d.links:
        out.append("Links: " + "; ".join(f"{k.replace('_', ' ')} {', '.join(v)}"
                                        for k, v in sorted(d.links.items())))
    out += [line for section in d.sections for line in section.lines]
    words = f"In the person's own words ({day(d.said_at)}):" if d.said else ""
    return out + [part for name, text in ((words, d.said), ("Body:", d.body)) if text
                  for part in (name, text)] + _history(d)


def _history(d: ItemDetail) -> list[str]:
    if d.history is not None and len(d.history) < 2 and not d.history_omitted:
        return ["History: this is the only version."]
    if d.history:
        return [f"History (oldest first{_history_more(d)}):", *_history_lines(d)]
    return []


def _history_lines(d: ItemDetail) -> list[str]:
    out = []
    for v in d.history or []:
        # each version says who declared it and through what, as a line in a pack
        # does. A version of an item merged into this one names that item and is
        # shown whole, body included: no other read reaches the merged text. It
        # shows no status: the merged item lives on in this one, and "active" there
        # would read as a rule still in force.
        out.append(f"  {day(v.recorded_at)} "
                   + (f"merged from {v.merged_from}" if v.merged_from
                      else "live" if v.live else "old")
                   + (f" {kinds.said(v.status)}" if v.status and not v.merged_from else "")
                   + f": {one_line(v.summary) if v.merged_from else clip(v.summary, 200)}"
                   + (f" {tag}" if (tag := provenance(v.origin, None, v.client, v.agent)) else ""))
        if v.merged_from and v.body:
            out += ["    Body:"] + [f"    {line}" for line in v.body.splitlines()]
        elif v.merged_from and v.body == "":
            out.append("    Body: cleared")
    return out


def get(result: GetResult) -> str:
    out: list[str] = []
    for d in result.items:
        if out:
            out.append("")
        out += _detail(d)
    for e in result.errors:
        if out:
            out.append("")
        out.append(f"{e.get('ref')}: {e.get('error')}")
    if result.not_shown:
        names = ", ".join(f'"{r}"' for r in result.not_shown)
        history = ", history=true" if any(d.history is not None for d in result.items) else ""
        out += ["", f"Not shown, over this answer's token budget: {', '.join(result.not_shown)}. "
                    f"Read them with get(items=[{names}]{history}) and the same project."]
    return "\n".join(out) or "Nothing found."


def projects(rows: Iterable[dict]) -> str:
    rows = list(rows)
    out = [f"Projects ({len(rows)}); pass one to context(project):"]
    for r in rows:
        title = f" ({r['title']})" if r.get("title") and r["title"].lower() != r["slug"] else ""
        desc = f": {clip(r['description'], 160)}" if r.get("description") else ""
        out.append(f"{r['slug']}{title}, {_n(int(r['memories']))} live entries{desc}")
    return "\n".join(out)


# --------------------------------------------------------------------------- writes


def forgotten(result: dict) -> str:
    ref = result.get("item")
    if result.get("deleted"):
        line = f"deleted {ref}: {result.get('versions', 0)} version(s) purged"
    else:
        line = (f"forgotten {ref}: no read shows it any more; its versions stay in the "
                "store, audited")
    if result.get("hard_delete_disabled"):
        line += "; hard delete is disabled on this server (ALLOW_HARD_DELETE), so it was forgotten instead"
    if result.get("followed_to"):
        line += f" (followed to {result['followed_to']}: the version you named is not the latest)"
    return line


def _proposal_line(entry: ProposalItem, *, qualify: bool) -> list[str]:
    proj = one_line(entry.project)
    ref = f"{proj}{entry.item}" if qualify else entry.item
    head = [ref, one_line(entry.type)]
    if entry.niche:
        head.append(f"@{one_line(entry.niche)}")
    extra = ""
    if entry.body_chars:
        extra = " +why" if entry.kind == "rule" else " +body"
    tag = provenance(entry.origin, entry.saved_at, entry.client, entry.agent)
    first = f"      {' '.join(head)}: {one_line(entry.summary)}{extra}" + (f" {tag}" if tag else "")
    lines = [first]
    if entry.replaces:
        lines.append(f"        replaces {one_line(entry.replaces.item)}: {clip(entry.replaces.summary, 200)}")
    if entry.body:
        label = "why" if entry.kind == "rule" else "details"
        lines.append(f"        {label}: {clip(entry.body, 240)}")
    return lines


def _proposal_groups(groups: list[ProposalsAreaGroup], *, qualify: bool) -> list[str]:
    out: list[str] = []
    for group in groups:
        out.append(f"  Area: {one_line(group.area) if group.area else '(project-wide)'}")
        for agent_group in group.agents:
            agent_label_text = agent_label(agent_group.agent) if agent_group.agent else "(unnamed)"
            out.append(f"    Agent: {agent_label_text}")
            for entry in agent_group.items:
                out.extend(_proposal_line(entry, qualify=qualify))
    return out


def _window_label(spec: str) -> str:
    """Format a ``since`` spec cleanly: relative durations as 'last 7d', ISO dates as
    'since 2026-12-01', and 'all' as 'all open'."""
    if spec == "all":
        return "all open"
    if len(spec) >= 2 and spec[-1] in "mhdw" and spec[:-1].isdigit():
        return f"last {spec}"
    if spec.endswith("T00:00:00+00:00") and len(spec) == 25:
        return f"since {spec[:10]}"
    return f"since {spec}"


def proposals(digest: ProposalsDigest) -> str:
    """Compact text view of the weekly review for terminals."""
    from . import proposals as _proposals

    qualify = digest.project is None
    scope = f"project {digest.project}" if digest.project else "all projects"
    window = _window_label(digest.since)
    if (digest.total_proposed == 0 and digest.decisions_total == 0
            and digest.failed_ideas_total == 0):
        out = [f"Weekly review ({scope}, {window}): no suggested rules, no new decisions or failed ideas."]
        if digest.older_proposed:
            out.append(f"Note: {_n(digest.older_proposed)} older suggested rule(s) waiting outside "
                       f"this window -- pass --all to show them.")
        return "\n".join(out)

    counts = [
        f"{_n(digest.total_proposed)} suggested rule" + ("" if digest.total_proposed == 1 else "s"),
        f"{_n(digest.decisions_total)} new decision" + ("" if digest.decisions_total == 1 else "s"),
        f"{_n(digest.failed_ideas_total)} new failed idea" + ("" if digest.failed_ideas_total == 1 else "s"),
    ]
    out = [f"Weekly review ({scope}, {window}): {', '.join(counts)}"]

    if digest.total_proposed:
        meta = [_n(digest.total_proposed)]
        if digest.older_proposed:
            meta.append(f"{_n(digest.older_proposed)} older waiting -- pass --all to show")
        if digest.proposed_truncated:
            shown = sum(g.total for g in digest.groups)
            meta.append(f"showing newest {_n(shown)}")
        out += ["", f"Suggested rules ({'; '.join(meta)}):"]
        out.extend(_proposal_groups(digest.groups, qualify=qualify))
        ref_placeholder = "<#n>" if digest.project else "<project#n>"
        proj_flag = f" --project {digest.project}" if digest.project else ""
        # Quoted for bash/zsh/PowerShell: unquoted '#' starts a comment and '<' redirects.
        out += [
            "",
            "Act on a suggestion (nothing blocks on review):",
            f'  put in force: {names.APP} update "{ref_placeholder}"{proj_flag} --status active',
            f'  decline:      {names.APP} update "{ref_placeholder}"{proj_flag} --status retired',
        ]
    elif digest.older_proposed:
        out += ["", f"Suggested rules: none in this window ({_n(digest.older_proposed)} older "
                "waiting -- pass --all to show)."]

    act_window = _window_label(digest.activity_since)
    if digest.decisions:
        meta = [f"read-only, {act_window}", _n(digest.decisions_total)]
        if digest.decisions_truncated:
            meta.append(f"showing newest {_n(len(digest.decisions))}")
        out += ["", f"New decisions ({'; '.join(meta)}):"]
        out.extend(_proposal_groups(_proposals.group_items(digest.decisions), qualify=qualify))

    if digest.failed_ideas:
        meta = [f"read-only, {act_window}", _n(digest.failed_ideas_total)]
        if digest.failed_ideas_truncated:
            meta.append(f"showing newest {_n(len(digest.failed_ideas))}")
        out += ["", f"New failed ideas ({'; '.join(meta)}):"]
        out.extend(_proposal_groups(_proposals.group_items(digest.failed_ideas), qualify=qualify))

    return "\n".join(out)
