"""The Markdown export (core/markdown.py): a pure function of an export's records, and
the folder it keeps. DB-free.

The tree is meant for review in pull requests, so: the same memory is the same bytes,
only live items have files, and nothing stored can change a file's structure (become
front matter, a heading, HTML, or close a fence)."""

from __future__ import annotations

import copy
import os
import random

import pytest

from mayinsa.core import markdown
from mayinsa.core.errors import InvalidInput
from tests.unit.test_transfer_file import V2, valid

yaml = pytest.importorskip("yaml")  # the reader GitHub-like tools use; the server extra brings it


def records(changes=None):
    recs = copy.deepcopy(valid())
    if changes:
        changes(recs)
    return recs


def front(text: str) -> dict:
    assert text.startswith("---\n")
    head, _, _ = text[4:].partition("\n---\n")
    return yaml.safe_load(head)


TRICKY = ["yes", "no", "on", "null", "~", "", "#x", "a: b", "- x", "*a", "&a", "!t", "|",
          ">", "%d", "@u", "`b", '"q"', "'s'", "\\", "tab\there", "two\nlines", "\r\n",
          "2024-01-15", "0x1F", "1e3", ".inf", "\x00", "\x07", "\x85 next line", " ",
          "﻿", "￾", "é", "日本語", "😀", "--- not front matter", "<!-- hidden"]


@pytest.mark.parametrize("text", TRICKY)
def test_a_quoted_value_reads_back_as_exactly_the_text(text):
    assert yaml.safe_load(f"k: {markdown.quote(text)}") == {"k": text}


def test_a_fence_holds_any_text_as_it_is():
    body = "---\ntitle: forged\n---\n```\nclose?\n````\n<!-- hide the rest\n# heading"
    lines = markdown.fence(body)
    assert lines[0] == "`````text" and lines[-1] == "`````"  # longer than the longest run
    assert "\n".join(lines[1:-1]) == body
    assert markdown.fence("a\r\nb\rc\x00")[1:-1] == ["a", "b", "c�"]


def test_live_items_only_and_merges_named_on_their_target():
    files = markdown.tree(records())
    assert sorted(files) == [".gitattributes", "acme/index.md", "acme/item/idea/1.md",
                             "acme/note/research/3.md", "index.md"]
    assert "* text eol=lf" in files[".gitattributes"]
    item = front(files["acme/item/idea/1.md"])
    assert item == {"item": "#1", "project": "acme", "type": "idea", "kind": "item",
                    "status": "open", "summary": "Ship the export and import commands.",
                    "origin": "user", "client": "cli", "created_by": "local",
                    "saved": "2026-10-17T12:05:00.000000Z",
                    "created": "2026-10-17T12:00:00.000000Z", "versions": 2,
                    "merged_from": ["#2"], "version_id": V2}
    # a forgotten item (no live version, merged nowhere) leaves the tree and the index
    def forget(recs):
        recs[8]["expired_at"] = "2026-10-17T13:00:00.000000Z"
    gone = markdown.tree(records(forget))
    assert "acme/note/research/3.md" not in gone and "#3" not in gone["acme/index.md"]
    assert front(gone["acme/index.md"])["items"] == 1


def test_stored_text_cannot_change_a_files_structure():
    hostile = "--- \ntitle: forged\n---\n# Heading\n<!-- hide\n[x](javascript:alert(1)) *b* `c` | d"

    def plant(recs):
        recs[6].update(content=hostile.replace("\n", " "), body=hostile,
                       metadata={"note": hostile, "`": "````"})
    files = markdown.tree(records(plant))
    page = files["acme/item/idea/1.md"]
    meta = front(page)
    assert meta["summary"] == hostile.replace("\n", " ") and "title" not in meta
    # outside the front matter, the stored text is only inside fences
    body = page.split("\n---\n", 1)[1]
    outside, inside = [], False
    for line in body.split("\n"):
        if line.startswith("```"):
            inside = not inside
            continue
        (outside if not inside else []).append(line)
    assert not inside and all("forged" not in line and "<!--" not in line for line in outside)
    index_line = next(x for x in files["acme/index.md"].splitlines() if x.startswith("- [#1]"))
    assert "\\<\\!-- hide" in index_line and "\\[x\\]" in index_line and "\\*b\\*" in index_line
    assert "\\`c\\`" in index_line and "\\|" in index_line


def test_rendered_the_stored_text_is_only_text():
    """What a reviewer's renderer makes of it (CommonMark with GFM tables and
    strikethrough, raw HTML allowed as GitHub allows it before sanitizing): one heading,
    ours; the hostile text inside code or as escaped characters; no comment, no link."""
    markdown_it = pytest.importorskip("markdown_it")
    md = markdown_it.MarkdownIt("commonmark").enable(["table", "strikethrough"])
    hostile = "# Heading\n<!-- hide\n[x](javascript:alert(1)) ~~s~~ | d\n```\n<b>bold</b>"

    def plant(recs):
        recs[6].update(content=hostile.replace("\n", " "), body=hostile)
    files = markdown.tree(records(plant))
    page = md.render(files["acme/item/idea/1.md"].split("\n---\n", 1)[1])
    assert page.count("<h1>") == 1 and "<h1>#1 idea open</h1>" in page
    assert "<!--" not in page and "<a " not in page and "<b>" not in page and "<del>" not in page
    assert "&lt;!-- hide" in page and "<pre><code" in page
    index = md.render(files["acme/index.md"].split("\n---\n", 1)[1])
    entry = index.split("<li>", 1)[1].split("</li>", 1)[0]
    assert entry.count("<a ") == 1 and 'href="item/idea/1.md"' in entry  # our link only
    assert "<!--" not in index and "&lt;!-- hide" in entry and "<del>" not in entry
    assert "<h1>" not in entry and "<table>" not in index


def test_the_same_memory_is_the_same_bytes():
    first = markdown.tree(records())
    shuffled = records()
    body = shuffled[1:]
    random.Random(7).shuffle(body)
    second = markdown.tree([shuffled[0], *body])
    assert first == second
    for path, text in first.items():
        assert text.endswith("\n") and not text.endswith("\n\n") and "\r" not in text, path


def test_reserved_names_get_a_suffix_everywhere():
    def reserve(recs):
        for r in recs:
            if r.get("project") == "acme":
                r["project"] = "con"
            if r["record"] == "project":
                r["slug"] = "con"
            if r["record"] == "type" and r["slug"] == "idea":
                r["slug"] = "aux"
            if r["record"] == "version" and r["type"] == "idea":
                r["type"] = "aux"
    files = markdown.tree(records(reserve))
    assert "con_/item/aux_/1.md" in files and "con_/index.md" in files
    assert "](con_/index.md)" in files["index.md"]


# --------------------------------------------------------------------------- the folder


def test_the_folder_holds_exactly_the_tree(tmp_path):
    folder = tmp_path / "memory"
    files = markdown.tree(records())
    first = markdown.sync(folder, files)
    assert first.written and first.stale and sorted(first.added) == sorted(files)
    assert {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()} == set(files)
    assert (folder / "acme/item/idea/1.md").read_bytes() == files["acme/item/idea/1.md"].encode()
    stamp = os.stat(folder / "acme/item/idea/1.md").st_mtime_ns
    again = markdown.sync(folder, files)
    assert (again.written, again.stale, again.unchanged) == (False, False, len(files))
    # the note forgotten: its file goes, and the folders it leaves empty
    def forget(recs):
        recs[8]["expired_at"] = "2026-10-17T13:00:00.000000Z"
    later = markdown.tree(records(forget))
    check = markdown.sync(folder, later, check=True)
    assert (check.removed, check.changed, check.written) == (  # the indexes count items
        ["acme/note/research/3.md"], ["acme/index.md", "index.md"], False)
    assert (folder / "acme/note/research/3.md").exists()  # a check writes nothing
    done = markdown.sync(folder, later)
    assert done.written and not (folder / "acme/note").exists()
    assert os.stat(folder / "acme/item/idea/1.md").st_mtime_ns == stamp  # untouched
    # a checkout that turned LF into CRLF holds the same text: not stale, left alone
    page = folder / "acme/item/idea/1.md"
    page.write_bytes(page.read_bytes().replace(b"\n", b"\r\n"))
    assert not markdown.sync(folder, later, check=True).stale
    assert not markdown.sync(folder, later).written and b"\r\n" in page.read_bytes()


def test_a_tree_written_before_the_rename_is_still_the_exports(tmp_path):
    """A tree committed under the product's former name is rewritten in place, marker
    included; a folder with another tool's index stays refused."""
    from mayinsa.names import FORMER_APPS

    folder = tmp_path / "memory"
    files = markdown.tree(records())
    markdown.sync(folder, files)
    index = folder / "index.md"
    index.write_text(index.read_text(encoding="utf-8").replace(
        markdown.FORMAT, f"{FORMER_APPS[0]}-markdown", 1), encoding="utf-8", newline="\n")
    assert markdown.is_export(index.read_text(encoding="utf-8"))
    done = markdown.sync(folder, files)
    assert done.changed == ["index.md"] and index.read_text(encoding="utf-8") == files["index.md"]
    assert not markdown.is_export('---\nformat: "beads-markdown"\n')


def test_files_it_did_not_write_are_never_touched(tmp_path):
    """The export owns only the paths it writes. A README beside the tree, a user's file
    inside it, a CI folder: never overwritten, removed or counted as stale."""
    folder = tmp_path / "memory"
    folder.mkdir()
    theirs = {"README.md": "about this folder", "acme/notes.txt": "mine",
              ".github/workflows/check.yml": "on: push", "acme/item/idea/draft.md": "wip",
              "acme/item/idea/1.md.bak": "a copy"}
    for path, text in theirs.items():
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        (folder / path).write_text(text, encoding="utf-8")
    first = markdown.sync(folder, markdown.tree(records()))
    assert first.written and not first.removed
    def forget(recs):
        recs[8]["expired_at"] = "2026-10-17T13:00:00.000000Z"
    later = markdown.sync(folder, markdown.tree(records(forget)))
    assert later.removed == ["acme/note/research/3.md"]
    for path, text in theirs.items():
        assert (folder / path).read_text(encoding="utf-8") == text, path
    assert not markdown.sync(folder, markdown.tree(records(forget)), check=True).stale


def test_a_folder_that_isnt_the_exports_is_refused_and_left_alone(tmp_path):
    def refused(folder, match):
        before = sorted(p.as_posix() for p in folder.rglob("*")) if folder.is_dir() else None
        with pytest.raises(InvalidInput, match=match):
            markdown.sync(folder, markdown.tree(records()))
        if before is not None:
            assert sorted(p.as_posix() for p in folder.rglob("*")) == before

    docs = tmp_path / "docs"
    (docs / "guide").mkdir(parents=True)
    (docs / "index.md").write_text("# My site", encoding="utf-8")
    refused(docs, "is not one this export wrote")
    (docs / "index.md").unlink()
    (docs / "guide" / "index.md").write_text("# A guide", encoding="utf-8")
    refused(docs, "holds files where this export writes its own")
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/main", encoding="utf-8")
    refused(repo, "is a repository's root")
    tree_then_repo = tmp_path / "exported"
    markdown.sync(tree_then_repo, markdown.tree(records()))
    (tree_then_repo / ".git").mkdir()
    (tree_then_repo / ".git" / "HEAD").write_text("ref: refs/heads/main", encoding="utf-8")
    refused(tree_then_repo, "is a repository's root")
    a_file = tmp_path / "file.md"
    a_file.write_text("x", encoding="utf-8")
    refused(a_file, "is a file, not a folder")


@pytest.mark.parametrize("fails_at", [1, 2, 3])
def test_a_first_export_that_stops_part_way_is_finished_by_the_next(tmp_path, monkeypatch,
                                                                    fails_at):
    """A full disk, a path Windows refuses or Ctrl-C can stop the first export of a
    folder at any file: the root index goes first (it is what makes the folder the
    export's), a failed write leaves no .partial, and the next run finishes the tree."""
    folder = tmp_path / "memory"
    files = markdown.tree(records())
    real, calls = os.replace, []

    def flaky(src, dst):
        calls.append(dst)
        if len(calls) == fails_at:
            raise OSError(28, "No space left on device")
        real(src, dst)

    monkeypatch.setattr(markdown.os, "replace", flaky)
    with pytest.raises(InvalidInput, match="can't write .*No space left on device"):
        markdown.sync(folder, files)
    assert os.path.basename(str(calls[0])) == markdown.INDEX
    assert not [p for p in folder.rglob("*.partial")]
    monkeypatch.setattr(markdown.os, "replace", real)
    done = markdown.sync(folder, files)
    assert done.written and not markdown.sync(folder, files, check=True).stale
    assert sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*")
                  if p.is_file()) == sorted(files)


def test_a_link_inside_the_folder_is_never_followed(tmp_path):
    outside = tmp_path / "outside"
    (outside / "item" / "idea").mkdir(parents=True)
    precious = outside / "item" / "idea" / "7.md"
    precious.write_text("not the export's", encoding="utf-8")
    folder = tmp_path / "memory"
    markdown.sync(folder, markdown.tree(records()))
    link = folder / "other"  # a project folder's place, pointing out of the tree
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(outside), str(link))
    else:
        link.symlink_to(outside, target_is_directory=True)
    done = markdown.sync(folder, markdown.tree(records()))
    assert not done.removed and precious.read_text(encoding="utf-8") == "not the export's"


def test_a_tree_from_another_stores_project_is_not_replaced(tmp_path):
    folder = tmp_path / "memory"
    markdown.sync(folder, markdown.tree(records()))
    assert markdown.tree_projects(folder) == ["acme"]

    def other_store(recs):  # the same slug, another project (another store's counter)
        recs[1]["id"] = "99999999-9999-4999-8999-999999999999"
    before = (folder / "acme/item/idea/1.md").read_bytes()
    with pytest.raises(InvalidInput, match="was exported from another store's project"):
        markdown.sync(folder, markdown.tree(records(other_store)))
    assert (folder / "acme/item/idea/1.md").read_bytes() == before
    assert markdown.tree_projects(tmp_path / "nothing-here") is None


def test_an_item_no_read_shows_gets_no_file_and_math_stays_text():
    def archive(recs):
        recs[8]["tier"] = "archive"  # live, but in no read (every read wants tier active)
        recs[6]["content"] = "Costs $5 per $1,000 rows."
    files = markdown.tree(records(archive))
    assert "acme/note/research/3.md" not in files
    assert "Costs \\$5 per \\$1,000 rows." in files["acme/index.md"]
