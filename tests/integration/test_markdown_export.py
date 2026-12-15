"""The CLI's `export --markdown`: the store's live memory as files, read the way a
reviewer reads a pull request.

The same memory gives the same files on either store; the tree follows writes (a new
item adds a file, a forgotten one removes it, an edit changes one line); `--check` says
when a committed tree is stale; and a tree holds the projects named or the folder's
bound one, never every project the store holds."""

from __future__ import annotations

import pytest

from mayinsa.core import markdown, service, transfer
from mayinsa.core.errors import InvalidInput
from mayinsa.names import APP, PROJECT_ENV
from tests.conftest import _activate
from tests.integration.test_transfer import _cli, _fresh, _import, _save, _session, _slug

_STORES = ("postgres", "sqlite")


@pytest.fixture(scope="module", params=_STORES)
def store_url(request, tmp_path_factory):
    yield _fresh(request.param, tmp_path_factory.mktemp("markdown"), "markdown_source")


@pytest.fixture()
def source(store_url):
    _activate(store_url)
    yield store_url
    _activate(store_url)


def test_the_same_memory_is_the_same_files_on_either_store(source, tmp_path):
    p = _slug()
    _session(p)
    here = markdown.tree(transfer.export([p]).records)
    lines = transfer.export([p]).lines
    _fresh("sqlite" if source.startswith("postgres") else "postgres", tmp_path, "markdown_there")
    _import(lines)
    assert markdown.tree(transfer.export([p]).records) == here
    # what a reviewer sees: live items only, the merged one named on its target
    assert f"{p}/item/idea/6.md" not in here  # merged into #4
    assert 'merged_from: ["#6"]' in here[f"{p}/item/idea/4.md"]
    assert f"{p}/item/idea/8.md" not in here  # forgotten
    assert "Check OneDrive, Dropbox and WSL drvfs paths." in here[f"{p}/item/idea/7.md"]


def test_the_cli_keeps_a_bound_folder_s_tree_and_checks_it(source, tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.chdir(repo)
    p = _slug()
    _cli("bind", p, url=source)  # creates the project, binds the repository
    item = _save(p, type="idea", content="Review memory changes beside the code.")
    wrote = _cli("export", "--markdown", "memory", url=source)
    assert wrote.stdout.startswith(f"wrote memory ({p}: ") and "added" in wrote.stdout
    path = repo / "memory" / p / "item" / "idea" / f"{item.item[1:]}.md"
    assert 'summary: "Review memory changes beside the code."' in path.read_text("utf-8")
    assert _cli("export", "--markdown", "memory", "--check", url=source).stdout.startswith(
        "memory is up to date")

    later = _save(p, type="idea", content="Fail CI when the memory tree is stale.")
    stale = _cli("export", "--markdown", "memory", "--check", url=source, ok=False)
    assert "memory is stale (1 added, 2 changed, 0 removed" in stale.stderr
    assert f"  added: {p}/item/idea/{later.item[1:]}.md" in stale.stderr
    _cli("export", "--markdown", "memory", url=source)
    service.forget(item.item, project=p)
    service.update(later.item, project=p, status="parked")
    stale = _cli("export", "--markdown", "memory", "--check", url=source, ok=False).stderr
    assert f"  removed: {p}/item/idea/{item.item[1:]}.md" in stale
    assert f"  changed: {p}/item/idea/{later.item[1:]}.md" in stale
    _cli("export", "--markdown", "memory", url=source)
    assert not path.exists()


def test_a_tree_keeps_its_own_projects_and_check_tells_stale_from_broken(
        source, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    a, b = _slug(), _slug()
    for s in (a, b):
        service.create_project(s)
        _save(s, type="idea", content=f"Keep {s}'s tree beside its code.")
    _cli("export", "--markdown", "memory", "--project", a, "--project", b, url=source)
    # run again from a folder bound to something else: the tree's own projects, still
    monkeypatch.setenv(PROJECT_ENV, _slug())
    first, second = sorted((a, b))  # the tree lists them by slug
    again = _cli("export", "--markdown", "memory", url=source)
    assert f"({first}, {second}: 0 added, 0 changed, 0 removed" in again.stdout
    _save(a, type="idea", content="A new idea after the tree was written.")
    stale = _cli("export", "--markdown", "memory", "--check", url=source, ok=False)
    assert stale.exit_code == 1
    assert (f"run `{APP} export --markdown memory --project {first} --project {second}`"
            in stale.stderr)
    # the check itself failing is another exit code, so CI tells the two apart
    broken = _cli("export", "--markdown", "memory", "--check", "--project", "nope", url=source,
                  ok=False)
    assert broken.exit_code == 2 and "NotFound" in broken.stderr
    for args, said in ((["--markdown", ""], "--markdown needs a folder"),
                       (["--markdown", "m2", "-o", "x.jsonl"], "give one of them")):
        refused = _cli("export", *args, url=source, ok=False)
        assert said in refused.stderr and not refused.stdout
    assert not (tmp_path / "m2").exists() and not (tmp_path / "x.jsonl").exists()


def test_naming_fewer_projects_never_deletes_the_others_files(source, tmp_path, monkeypatch):
    """A tree holding a and b, exported with only --project b (the README's way to add
    global, done wrong): refused, naming a, before anything is written. A project the
    store no longer has is the exception: its memory is gone, so its files go."""
    monkeypatch.chdir(tmp_path)
    a, b = sorted((_slug(), _slug()))
    for s in (a, b):
        service.create_project(s)
        _save(s, type="idea", content=f"Keep {s}'s files where they are.")
    _cli("export", "--markdown", "memory", "--project", a, "--project", b, url=source)
    before = sorted(p.as_posix() for p in (tmp_path / "memory").rglob("*"))
    refused = _cli("export", "--markdown", "memory", "--project", b, url=source, ok=False)
    assert f"memory also holds '{a}', which this export doesn't name" in refused.stderr
    assert f"add --project {a}" in refused.stderr
    assert sorted(p.as_posix() for p in (tmp_path / "memory").rglob("*")) == before
    service.forget("#1", project=a, force=True)  # a's only item purged, then a itself
    from tests.sql import tx

    with tx() as cur:
        cur.execute("DELETE FROM fg_projects WHERE slug = %s", (a,))
    done = _cli("export", "--markdown", "memory", "--project", b, url=source)
    assert "removed" in done.stdout and not (tmp_path / "memory" / a).exists()


def test_a_tree_never_holds_every_project_by_default(source, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # no repository, no binding
    refused = _cli("export", "--markdown", "memory", url=source, ok=False)
    assert "InvalidInput" in refused.stderr and not (tmp_path / "memory").exists()
    with pytest.raises(InvalidInput, match="name the projects the Markdown tree holds"):
        markdown.export([], tmp_path / "memory")  # the core too: no names is never "all"
    assert "--check goes with --markdown" in _cli("export", "--check", url=source,
                                                   ok=False).stderr
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes" / "mine.md").write_text("mine", encoding="utf-8")
    p = _slug()
    service.create_project(p)
    # a file of the user's beside the tree is theirs: written around, never touched
    _cli("export", "--markdown", "notes", "--project", p, url=source)
    assert (tmp_path / "notes" / "index.md").exists()
    assert (tmp_path / "notes" / "mine.md").read_text(encoding="utf-8") == "mine"
    # a folder holding a page where the tree writes its index is refused, untouched
    (tmp_path / "site").mkdir()
    (tmp_path / "site" / "index.md").write_text("# My site", encoding="utf-8")
    said = _cli("export", "--markdown", "site", "--project", p, url=source, ok=False).stderr
    assert "is not one this export wrote" in said
    assert (tmp_path / "site" / "index.md").read_text(encoding="utf-8") == "# My site"
