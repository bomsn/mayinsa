"""Markdown export: a project's live memory as files, for review in pull requests.

One way only: the store stays the source of truth, and an edit made in a pull request
goes back through ``update`` (so dedup, origin and the rule guard still apply). The tree
is a pure function of an export (``transfer.export``: one snapshot, canonical values),
so the same memory is the same bytes on either store and on every run: a diff shows
only what changed in memory.

Layout (every name from slugs, kinds and numbers, never from stored text):
  index.md                              the format marker and the projects
  <project>/index.md                    every live item by kind, then number
  <project>/<kind>/<type>/<n>.md        one item: front matter, then its body

An item's file holds its live version: summary, status, niche, key, scores, provenance
(origin, client, author, saved and created times), its links, metadata and body. A
superseded version is history (``get(history)``), so it has no file; a forgotten or
merged item leaves the tree (a merged one is named by the item it went into).

Stored text can't change the file's structure: the front matter is the exporter's and
comes first, every value in it is a double-quoted YAML string with every character a
YAML parser would read otherwise escaped, and the body and metadata sit in fences longer
than any run of backticks inside them, so ``---``, ``<!--``, HTML and headings in stored
text stay text.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import names
from .taxonomy import slugify
from . import render
from .errors import InvalidInput

FORMAT = f"{names.APP}-markdown"
# The marker a tree written before the product's rename carries (names.FORMER_APPS).
FORMER_FORMATS = tuple(f"{former}-markdown" for former in names.FORMER_APPS)
VERSION = 1
INDEX = "index.md"
# Git converts text to CRLF on checkout where core.autocrlf is set (Windows' default),
# and a converted file would read as changed to every --check after it: the tree keeps
# its own line endings.
GITATTRIBUTES = ".gitattributes"
_GITATTRIBUTES = (f"# Written by {names.APP} export --markdown: these files keep LF line "
                  "endings on every checkout.\n* text eol=lf\n")
# On every page: an agent that greps the repository must not take a copy for the memory.
_SNAPSHOT = (f"_A one-way snapshot written by `{names.APP} export --markdown`: memory "
             f"itself is read with `{names.APP} get` and changed with `{names.APP} update`, "
             "never by editing this file._")

# Windows can't create a file or folder by these names (in any case, with any
# extension); a slug that is one gets a trailing '_' on every platform, so the tree is
# the same everywhere (slugify never writes '_', so no other slug can collide with it).
_RESERVED = frozenset(["con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)),
                       *(f"lpt{i}" for i in range(1, 10))])

# Characters a YAML 1.2 double-quoted scalar must not hold raw (or that a YAML 1.1
# parser reads as a line break), written as escapes: C0 and C1 controls, DEL, the
# Unicode line and paragraph separators, the byte-order mark and the two non-characters.
_YAML_UNSAFE = re.compile("[\x00-\x1f\x7f-\x9f  ﻿￾￿]")
# What stored text may not say as itself in the middle of an index line (it never
# starts one, so no block marker can take effect): emphasis, code spans, links and
# images, HTML and entities, strikethrough, table pipes, and the escape itself, each
# backslash-escaped (CommonMark 2.4: any ASCII punctuation may be).
_INLINE = re.compile(r"([\\`*_\[\]<>&!~|$])")  # ($: GitHub renders $...$ as math)
_SUMMARY_IN_INDEX = 120

# The only paths the export writes, so the only ones it ever overwrites or removes: a
# file of any other name in its folder (a README, a .git) is not its own and is left
# alone. Slugs are [a-z0-9-] (a reserved name with its '_').
_SLUG = r"[a-z0-9][a-z0-9-]*_?"
_KINDS = "rule|record|item|note|pointer"
_OWNED = re.compile(rf"(?:{re.escape(INDEX)}|\.gitattributes|{_SLUG}/{re.escape(INDEX)}"
                    rf"|{_SLUG}/(?:{_KINDS})/{_SLUG}/[0-9]+\.md)(?:\.partial)?")


def _name(slug: str) -> str:
    return f"{slug}_" if slug.split(".")[0] in _RESERVED else slug


def quote(text: str) -> str:
    """A YAML double-quoted scalar (also a JSON string) holding exactly ``text``."""
    body = text.replace("\\", "\\\\").replace('"', '\\"')
    return '"' + _YAML_UNSAFE.sub(lambda m: f"\\u{ord(m.group()):04x}", body) + '"'


def _flow(value: Any) -> str:
    """A JSON value as one YAML flow line (JSON is YAML 1.2 flow syntax), its strings
    escaped as ``quote`` escapes them."""
    if isinstance(value, str):
        return quote(value)
    if isinstance(value, dict):
        return "{" + ", ".join(f"{quote(k)}: {_flow(v)}" for k, v in sorted(value.items())) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(_flow(v) for v in value) + "]"
    return json.dumps(value)


def fence(text: str, info: str = "text") -> list[str]:
    """Lines of a fenced block holding ``text`` as it is: the fence is longer than any
    run of backticks in it, so nothing inside can close it (CommonMark 4.5)."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    mark = "`" * max(3, longest + 1)
    body = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "�")
    return [mark + info, *body.split("\n"), mark]


def inline(text: str) -> str:
    """Stored text inside one line of Markdown (clipped, one line): read as text only."""
    return _INLINE.sub(r"\\\1", render.clip(text, _SUMMARY_IN_INDEX))


def _front(fields: list[tuple[str, Any]]) -> list[str]:
    lines = ["---"]
    for key, value in fields:
        if value is None or value == {} or value == []:
            continue
        if isinstance(value, bool) or isinstance(value, (int, float)):
            lines.append(f"{key}: {json.dumps(value)}")
        elif isinstance(value, str):
            lines.append(f"{key}: {quote(value)}")
        else:
            lines.append(f"{key}: {_flow(value)}")
    return lines + ["---"]


class _Item:
    def __init__(self, head: dict[str, Any]) -> None:
        self.head = head
        self.no = head["item_no"]
        self.versions = 0
        self.created = head["recorded_at"]
        self.links: dict[str, set[int]] = defaultdict(set)


def tree(records: list[dict[str, Any]]) -> dict[str, str]:
    """The Markdown tree of an export's records: relative path -> file text."""
    projects: dict[str, dict[str, Any]] = {}
    types: dict[tuple[str, str], dict[str, Any]] = {}
    versions: dict[str, list[dict[str, Any]]] = defaultdict(list)
    links: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in records:
        kind = r["record"]
        if kind == "project":
            projects[r["slug"]] = r
        elif kind == "type":
            types[(r["project"], r["slug"])] = r
        elif kind == "version":
            versions[r["project"]].append(r)
        elif kind == "link":
            links[r["project"]].append(r)
    files: dict[str, str] = {}
    listed = []
    for slug in sorted(projects):
        items = _live_items(versions[slug], links[slug])
        listed.append((slug, projects[slug], len(items)))
        folder = _name(slug)
        for item in items.values():
            t = types[(slug, item.head["type"])]
            files[f"{folder}/{_path(t, item)}"] = _item_file(slug, t, item)
        files[f"{folder}/{INDEX}"] = _project_index(slug, projects[slug], types, items)
    files[INDEX] = _root_index(listed)
    files[GITATTRIBUTES] = _GITATTRIBUTES
    return dict(sorted(files.items()))


def _path(t: dict[str, Any], item: _Item) -> str:
    return f"{t['kind']}/{_name(t['slug'])}/{item.no}.md"


def _live_items(versions: list[dict[str, Any]], links: list[dict[str, Any]]) -> dict[int, _Item]:
    """Items with a live version, by number; links between two of them, both ways."""
    items: dict[int, _Item] = {}
    for v in versions:
        if v["expired_at"] is None and v["tier"] == "active":  # live, as every read says
            items[v["item_no"]] = _Item(v)
    for v in versions:
        item = items.get(v["item_no"])
        if item is not None:
            item.versions += 1
            item.created = min(item.created, v["recorded_at"])
    for link in links:
        a, b, kind = link["from_item"], link["to_item"], link["kind"]
        if kind == "merged_into":
            if b in items:  # what was merged in is the target's history
                items[b].links["merged_from"].add(a)
        elif a in items and b in items:
            name = "similar" if kind == "possible_dup" else kind
            items[a].links[name].add(b)
            items[b].links["similar" if kind == "possible_dup" else
                           "superseded_by" if kind == "supersedes" else kind].add(a)
    return dict(sorted(items.items()))


def _refs(numbers: set[int]) -> list[str]:
    return [f"#{n}" for n in sorted(numbers)]


def _item_file(project: str, t: dict[str, Any], item: _Item) -> str:
    v = item.head
    front = _front([
        ("item", f"#{item.no}"), ("project", project), ("type", t["slug"]),
        ("kind", t["kind"]), ("status", v["status"]), ("niche", v["niche"]),
        ("summary", v["content"]), ("key", v["subject"]), ("external_id", v["external_id"]),
        ("fields", v["fields"]), ("origin", v["origin"]), ("client", v["client"]),
        ("agent", v.get("agent")), ("created_by", v["created_by"]), ("saved", v["recorded_at"]),
        ("created", item.created), ("versions", item.versions),
        *((kind, _refs(nos)) for kind, nos in sorted(item.links.items())),
        ("version_id", v["id"]),
    ])
    where = f" @{v['niche']}" if v["niche"] else ""
    status = f" {v['status']}" if v["status"] else ""
    # the summary is in the front matter only (exact, quoted): a reworded summary is one
    # changed line in a diff, and nothing stored starts a line of the page
    lines = [*front, "", f"# #{item.no} {t['slug']}{status}{where}", "", _SNAPSHOT]
    if v["body"] is not None:
        lines += ["", "Body:", *fence(v["body"])]
    if v["metadata"]:
        lines += ["", "Metadata:", *fence(json.dumps(v["metadata"], ensure_ascii=False,
                                                     sort_keys=True, indent=2), "json")]
    return "\n".join(lines) + "\n"


def _project_index(slug: str, project: dict[str, Any], types: dict, items: dict[int, _Item]) -> str:
    by_kind: dict[str, list[str]] = defaultdict(list)
    for item in items.values():
        t = types[(slug, item.head["type"])]
        v = item.head
        status = f" {v['status']}" if v["status"] else ""
        where = f" @{v['niche']}" if v["niche"] else ""
        by_kind[t["kind"]].append(f"- [#{item.no}]({_path(t, item)}) {t['slug']}{status}"
                                  f"{where}: {inline(v['content'])}")
    lines = [*_front([("project", slug), ("id", project["id"]), ("title", project["title"]),
                      ("items", len(items))]), "", f"# {slug}", "", _SNAPSHOT, ""]
    if not items:
        lines.append("No live items.")
    for kind in sorted(by_kind):
        lines += [f"## {kind} ({len(by_kind[kind])})", "", *by_kind[kind], ""]
    return "\n".join(lines).rstrip("\n") + "\n"


def _root_index(listed: list[tuple[str, dict[str, Any], int]]) -> str:
    lines = [*_front([("format", FORMAT), ("version", VERSION),
                      ("projects", [slug for slug, _, _ in listed])]), "",
             f"# {names.APP} memory", "",
             f"Written by `{names.APP} export --markdown`, one way: change memory with "
             f"`{names.APP} update`, not by editing these files.", ""]
    lines += [f"- [{slug}]({_name(slug)}/{INDEX}): {count} live items" for slug, _, count in listed]
    return "\n".join(lines) + "\n"


def is_export(index_text: str) -> bool:
    """Whether a root index.md is one this exporter wrote (before the product's rename
    too: such a tree is rewritten in place, its marker included)."""
    return any(index_text.startswith(f"---\nformat: {quote(name)}\n")
               for name in (FORMAT, *FORMER_FORMATS))


def _front_value(text: str, key: str) -> Any:
    """A value this exporter wrote into a file's front matter (quoted JSON), or None."""
    head = text.split("\n---\n", 1)[0]
    match = re.search(rf"^{re.escape(key)}: (.+)$", head, flags=re.MULTILINE)
    try:
        return json.loads(match.group(1)) if match else None
    except ValueError:
        return None


# --------------------------------------------------------------------------- the folder


def tree_projects(folder: Path) -> list[str] | None:
    """The projects an earlier export wrote into ``folder`` (its root index says), or
    None when it holds no export."""
    root = _read(folder / INDEX)
    listed = _front_value(root, "projects") if is_export(root) else None
    return [p for p in listed if isinstance(p, str)] if isinstance(listed, list) else None


def export(projects: list[str], folder: Path, *, check: bool = False) -> Sync:
    """The projects' live memory into ``folder`` as Markdown (read in one snapshot, as
    a JSONL export reads), or with ``check`` only what would change."""
    from . import transfer

    if not projects:  # a JSONL export of no names is every project; a tree never is
        raise InvalidInput("name the projects the Markdown tree holds (it is meant to be "
                           "committed: only the projects that repository's work belongs to)")
    # A tree holding other projects keeps them: exporting fewer would delete their files,
    # which is never what naming one project means. A project the store no longer has is
    # the exception: its memory is gone, so its files go too.
    from ..store import get_store

    records = transfer.export(projects).records  # a project it doesn't have is said first
    named = {slugify(p) for p in projects}
    with get_store().read() as tx:
        left_out = [p for p in tree_projects(folder) or []
                    if p not in named and tx.project(p) is not None]
    if left_out:
        also = " ".join(f"--project {p}" for p in left_out)
        raise InvalidInput(f"{folder} also holds {', '.join(map(repr, left_out))}, which this "
                           "export doesn't name: their files would be removed. Name every "
                           f"project the tree holds (add {also}), or export into another folder")
    return sync(folder, tree(records), check=check)


@dataclass
class Sync:
    folder: str
    added: list[str]
    changed: list[str]
    removed: list[str]
    unchanged: int
    written: bool  # False: --check (or nothing to do)

    @property
    def stale(self) -> bool:
        return bool(self.added or self.changed or self.removed)


def sync(folder: Path, files: dict[str, str], *, check: bool = False) -> Sync:
    """Make the export's files in ``folder`` exactly ``files`` (or, with ``check``, only
    say what differs).

    The export owns only the paths it writes (``_OWNED``); any other file in the folder
    is someone else's and is never touched or counted. The folder may be missing or
    empty of such paths, or hold an earlier export (its root index says so); a folder
    with a ``.git`` in it is refused, as a repository's root is the repository's (its
    index.md and .gitattributes are its own). A tree whose project came from another
    store (another project id, in its index) is refused, not replaced. Links (symlinks,
    junctions) are never followed. Each file is written whole (beside its place, then
    renamed over it); one already right is left alone; stale ones are removed, with the
    folders they leave empty."""
    if folder.exists() and not folder.is_dir():
        raise InvalidInput(f"{folder} is a file, not a folder")
    if (folder / ".git").exists():
        raise InvalidInput(f"{folder} is a repository's root (it holds .git): export into a "
                           "folder of its own inside it, such as memory/")
    root = folder / INDEX
    if root.exists() and not is_export(_read(root)):
        raise InvalidInput(f"{root} is not one this export wrote; export into an empty "
                           "folder, or one an earlier markdown export wrote")
    present = _owned_files(folder)
    if present and not root.exists():
        raise InvalidInput(f"{folder} holds files where this export writes its own "
                           f"({', '.join(sorted(present)[:3])}) but no export index; export "
                           "into an empty folder, or one an earlier markdown export wrote")
    wanted = {path: text.encode("utf-8") for path, text in files.items()}
    for path in sorted(set(wanted) & set(present)):
        if path.endswith(f"/{INDEX}"):
            had = _front_value(_read(folder / path), "id")
            will = _front_value(files[path], "id")
            if had and will and had != will:
                raise InvalidInput(
                    f"{folder}/{path} was exported from another store's project of that name "
                    f"(id {had}; this store's is {will}): exporting would replace one "
                    "memory with another. Export into another folder, or remove that one")
    added = sorted(set(wanted) - set(present))
    removed = sorted(set(present) - set(wanted))
    # a file whose only difference is CRLF line endings (a checkout that converted it)
    # holds the same text: it is not stale, and is left as it is
    changed = sorted(p for p in set(wanted) & set(present)
                     if present[p].read_bytes().replace(b"\r\n", b"\n") != wanted[p])
    result = Sync(folder=str(folder), added=added, changed=changed, removed=removed,
                  unchanged=len(wanted) - len(added) - len(changed), written=False)
    if check or not result.stale:
        return result
    # The root index first: it is what marks the folder as this export's, so a run that
    # stops part way (a full disk, a path too long for Windows, Ctrl-C) leaves a folder
    # the next run recognizes and finishes, never one it must refuse.
    for path in sorted([*added, *changed], key=lambda p: (p != INDEX, p)):
        target = folder / path
        partial = target.with_name(target.name + ".partial")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            partial.write_bytes(wanted[path])
            os.replace(partial, target)
        except OSError as e:
            with contextlib.suppress(OSError):
                partial.unlink()
            raise InvalidInput(f"can't write {target}: {e.strerror or e}; files written "
                               "before it are in place, and the next export finishes the "
                               "rest") from e
    for path in removed:
        try:
            present[path].unlink()
        except OSError as e:
            raise InvalidInput(f"can't remove {present[path]}: {e.strerror or e}; the next "
                               "export removes it") from e
    for directory in sorted({p for path in removed for p in (folder / path).parents
                             if folder in p.parents}, key=lambda p: -len(p.parts)):
        if directory.is_dir() and not any(directory.iterdir()):
            directory.rmdir()
    result.written = True
    return result


def _is_link(path: Path) -> bool:
    return path.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(path))


def _owned_files(folder: Path) -> dict[str, Path]:
    """The files in ``folder`` at paths the export writes (leftover ``.partial``s too),
    found by walking only as deep as its layout goes and never through a link: nothing
    else in the folder is the export's, and nothing outside it is reached."""
    if not folder.is_dir():
        return {}
    found: dict[str, Path] = {}

    def walk(directory: Path, depth: int) -> None:
        for entry in sorted(directory.iterdir()):
            if _is_link(entry):
                continue
            relative = entry.relative_to(folder).as_posix()
            if entry.is_dir():
                if depth < 3 and not entry.name.startswith("."):
                    walk(entry, depth + 1)
            elif entry.is_file() and _OWNED.fullmatch(relative):
                found[relative] = entry

    walk(folder, 0)
    return found


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""
