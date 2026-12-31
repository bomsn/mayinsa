"""Which project a folder's work belongs to, and how a local call's project is chosen."""

from __future__ import annotations

from pathlib import Path

import pytest

from mayinsa import names
from mayinsa.core.errors import InvalidInput
from mayinsa.local import binding

UUID = "0b0d3c5e-5e3a-4c1e-9d0e-1c2b3a4d5e6f"


def _bind(folder: Path, text: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / names.BINDING_FILE).write_text(text, encoding="utf-8")


def test_the_nearest_binding_up_to_the_repository_root_names_the_project(tmp_path):
    repo = tmp_path / "work" / "acme"
    deep = repo / "src" / "pkg"
    deep.mkdir(parents=True)
    (repo / ".git").mkdir()
    _bind(repo, 'project = "Acme Corp"\n')
    found = binding.find(deep, env={})
    assert (found.project, found.source) == ("acme-corp", str(repo / names.BINDING_FILE))
    # a nearer file wins
    _bind(repo / "src", 'project = "acme-src"\n')
    assert binding.find(deep, env={}).project == "acme-src"


def test_a_binding_outside_the_repository_never_reaches_into_it(tmp_path):
    _bind(tmp_path / "work", 'project = "everything"\n')
    repo = tmp_path / "work" / "acme"
    (repo / ".git").mkdir(parents=True)
    assert binding.find(repo, env={}).project is None
    # a worktree or submodule marks its root with a .git file
    other = tmp_path / "work" / "worktree"
    other.mkdir()
    (other / ".git").write_text("gitdir: ../acme/.git/worktrees/x\n")
    assert binding.find(other, env={}).project is None
    # outside any repository the search goes on up
    plain = tmp_path / "work" / "notes" / "2026"
    plain.mkdir(parents=True)
    assert binding.find(plain, env={}).project == "everything"


def test_the_clients_setting_wins_and_claude_codes_project_dir_is_where_to_look(tmp_path):
    repo = tmp_path / "acme"
    (repo / ".git").mkdir(parents=True)
    _bind(repo, 'project = "acme"\n')
    assert binding.find(repo, env={names.PROJECT_ENV: "Pinned"}).project == "pinned"
    assert binding.find(env={"CLAUDE_PROJECT_DIR": str(repo)}).project == "acme"
    assert binding.start_folder({"CLAUDE_PROJECT_DIR": ""}) == Path.cwd()


def test_a_binding_that_cant_be_read_says_why(tmp_path):
    _bind(tmp_path, "project = \n")
    bad = binding.find(tmp_path, env={})
    assert bad.project is None and "can't be read as TOML" in bad.error
    _bind(tmp_path, 'name = "acme"\n')
    assert 'names no project; it should say project = "<name>"' in binding.find(
        tmp_path, env={}).error
    with pytest.raises(InvalidInput, match="names no project"):
        binding.project(binding.find(tmp_path, env={}), None)


def test_the_project_a_call_names_wins_and_dot_or_nothing_means_the_bound_one():
    bound = binding.Binding("acme", f"/r/{names.BINDING_FILE}", "/r")
    assert binding.project(bound, "other") == "other"
    assert binding.project(bound, None) == "acme"
    assert binding.project(bound, "") == "acme"  # a client that fills every field
    assert binding.project(bound, ".") == "acme"
    unbound = binding.Binding(None, None, "/tmp/x")
    with pytest.raises(InvalidInput, match=r"no project is bound to /tmp/x: pass project, or "
                                           rf"bind this folder with `{names.APP} bind <project>`"):
        binding.project(unbound, None)
    # a server has no folder to be bound by
    with pytest.raises(InvalidInput, match="only a local client has"):
        binding.project(None, ".")


def test_an_item_reference_takes_the_bound_project_only_when_it_needs_one():
    bound = binding.Binding("acme", f"/r/{names.BINDING_FILE}", "/r")
    scope = binding.scope_refs
    # every reference a bare number: the bound project frames them (and reads "#3")
    assert scope(bound, None, ["#3"]) == ("acme", ["#3"])
    assert scope(bound, "", ["12", None]) == ("acme", ["12", None])  # no merged_into given
    # a version id or project#n names its own project: a default must not narrow it
    assert scope(bound, None, [UUID]) == (None, [UUID])
    assert scope(bound, None, ["side#4"]) == (None, ["side#4"])
    # mixed: the bare ones are the bound project's, the others keep their own
    assert scope(bound, None, ["#1", UUID]) == (None, ["acme#1", UUID])
    assert scope(bound, None, [UUID, "#1"]) == (None, [UUID, "acme#1"])  # merged_into "#1"
    # a project named on the call frames them all, as on a server
    assert scope(bound, "side", [UUID, "#1"]) == ("side", [UUID, "#1"])
    assert scope(bound, ".", ["#1"]) == ("acme", ["#1"])
    assert scope(binding.Binding(None, None, "/r"), None, ["#3"]) == (None, ["#3"])
    assert scope(None, None, ["#3", UUID]) == (None, ["#3", UUID])


def test_a_binding_written_with_a_bom_reads_and_a_broken_one_is_said_for_item_numbers(tmp_path):
    (tmp_path / names.BINDING_FILE).write_bytes('project = "acme"\n'.encode("utf-8-sig"))
    assert binding.find(tmp_path, env={}).project == "acme"
    (tmp_path / names.BINDING_FILE).write_text("project = [\n", encoding="utf-8")
    broken = binding.find(tmp_path, env={})
    # a bare #n needs the binding: its error, not "pass the project"
    with pytest.raises(InvalidInput, match="can't be read as TOML"):
        binding.scope_refs(broken, None, ["#3"])
    assert binding.scope_refs(broken, None, [UUID]) == (None, [UUID])  # needs no binding


def test_a_list_takes_the_bound_project_only_when_filtered():
    bound = binding.Binding("acme", f"/r/{names.BINDING_FILE}", "/r")
    assert binding.listing(bound, None, []) is None  # the projects
    assert binding.listing(bound, "", []) is None
    assert binding.listing(bound, None, ["kind"]) == "acme"
    assert binding.listing(bound, ".", []) == "acme"
    assert binding.listing(bound, "side", ["kind"]) == "side"
    with pytest.raises(InvalidInput, match=r"^kind, status need a project: no project is "
                                           r"bound to /r"):
        binding.listing(binding.Binding(None, None, "/r"), None, ["kind", "status"])


def test_a_working_folder_that_is_gone_is_said_not_raised(monkeypatch):
    def gone():
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(Path, "cwd", staticmethod(gone))
    found = binding.find(env={})
    assert found.project is None and found.error.startswith("the working folder can't be read")
    with pytest.raises(InvalidInput, match="the working folder can't be read"):
        binding.project(found, None)


def test_bind_writes_a_file_the_search_reads_back(tmp_path):
    path = binding.write(tmp_path, "Acme Corp")
    assert path.read_text(encoding="utf-8").endswith('project = "acme-corp"\n')
    assert binding.find(tmp_path, env={}).project == "acme-corp"
