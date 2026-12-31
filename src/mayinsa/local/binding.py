"""Which project a folder's work belongs to, so a local client can leave ``project`` out.

Resolved once per process: ``names.PROJECT_ENV`` when the client's configuration sets
it, else the nearest ``names.BINDING_FILE`` (``project = "acme"``; written by the
``bind`` command) in the folder the work happens in or a parent, up to and including the
repository's root: a binding outside a repository never reaches into it. The folder is
``CLAUDE_PROJECT_DIR`` when Claude Code sets it (its documented project root for MCP
servers), else the working directory (Codex starts a server in the session's folder).
A file can be committed, so every clone, worktree and teammate's agent lands in the same
project, or kept out of git. The project an agent names always wins; a binding only
fills the gap. (MCP roots would say the same, but the protocol deprecated them.)

A binding fills ``project`` where a call needs one and left it out: for item tools,
only for a bare ``#n`` (a version id or ``project#n`` names its own project, and a
project the agent never named must not narrow it; see ``scope_refs``). It is looked up
again on every call, so ``bind`` takes effect in a session already running.
"""

from __future__ import annotations

import os
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from .. import names
from ..core import hygiene, refs
from ..core.errors import InvalidInput, MemError, NotFound
from ..core.slugs import slugify

# A project argument meaning "the bound one", for commands where it is positional.
HERE = "."


@dataclass(frozen=True)
class Binding:
    project: str | None
    source: str | None  # the file or setting that named it; None when nothing did
    cwd: str
    error: str | None = None  # a binding file that couldn't be read, and why

    def missing(self) -> str:
        if self.error:
            return self.error
        return (f"no project is bound to {self.cwd}: pass project, or bind this folder "
                f"with `{names.APP} bind <project>` (it writes {names.BINDING_FILE})")


def _read(path: Path) -> str:
    try:
        # utf-8-sig: Windows editors write a BOM, which TOML would read as a stray character
        data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise InvalidInput(f"{path} can't be read as TOML: {e}") from None
    value = data.get("project")
    if not isinstance(value, str) or not value.strip():
        raise InvalidInput(f'{path} names no project; it should say project = "<name>"')
    return slugify(value)


def start_folder(env: Mapping[str, str] | None = None) -> Path:
    env = os.environ if env is None else env
    project_dir = hygiene.given(env.get("CLAUDE_PROJECT_DIR"))
    return Path(project_dir) if project_dir else Path.cwd()


def find(cwd: Path | None = None, env: Mapping[str, str] | None = None) -> Binding:
    env = os.environ if env is None else env
    if cwd is None:
        try:
            cwd = start_folder(env)
        except OSError as e:  # the folder the client started in was removed meanwhile
            return Binding(None, None, "?", f"the working folder can't be read: {e}")
    named = hygiene.given(env.get(names.PROJECT_ENV))
    if named:
        try:
            return Binding(slugify(named), names.PROJECT_ENV, str(cwd))
        except MemError as e:
            return Binding(None, names.PROJECT_ENV, str(cwd), f"{names.PROJECT_ENV}: {e}")
    for folder in (cwd, *cwd.parents):
        candidate = folder / names.BINDING_FILE
        if candidate.is_file():
            try:
                return Binding(_read(candidate), str(candidate), str(cwd))
            except MemError as e:
                return Binding(None, str(candidate), str(cwd), str(e))
        if (folder / ".git").exists():  # the repository's root: look no further
            break
    return Binding(None, None, str(cwd))


def repository_root(folder: Path) -> Path | None:
    for candidate in (folder, *folder.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def project(binding: Binding | None, given: str | None) -> str:
    """The project a call acts on: the one it names, else the bound one."""
    given = hygiene.given(given)
    if given is not None and given.strip() != HERE:
        return given
    if binding is not None and binding.project:
        return binding.project
    if binding is None:
        raise InvalidInput("pass project" + (" (\".\" means the folder's bound project, "
                                              "which only a local client has)"
                                              if given is not None else ""))
    raise InvalidInput(binding.missing())


def project_exists(slug: str) -> bool:
    """Whether whoever sits at this machine has the project: on a server with accounts,
    another account's project of the same name is not theirs."""
    from .. import identity
    from ..core import workspaces
    from ..store import get_store

    me = identity.current() or identity.Caller(actor=names.LOCAL_ACTOR)
    with identity.acting_as(workspaces.operating(me)), get_store().read() as tx:
        return tx.project(slug) is not None


def bound_exists(binding: Binding | None, given: str | None, slug: str) -> None:
    """A project taken from the folder's binding exists, or the answer says where the
    binding comes from and how to create the project: a fresh clone of a repository that
    commits its binding meets this first, and "project 'x' does not exist" alone doesn't
    say why x. A project the call names itself is the core's to look up."""
    given = hygiene.given(given)
    if binding is None or not binding.project or slug != binding.project:
        return
    if given is not None and given.strip() != HERE:
        return
    if project_exists(slug):
        return
    raise NotFound(f"project {slug!r} doesn't exist yet; this folder is bound to it "
                   f"({binding.source}): `{names.APP} bind {slug}` creates it, or a "
                   "remember with create_missing")


def scope_refs(binding: Binding | None, given: str | None,
               item_refs: Iterable[str | None]) -> tuple[str | None, list[str | None]]:
    """``(project, references)`` for a call naming items, every reference it acts on
    included (``merged_into`` too). A project named on the call frames them all, as
    on a server. Left out, a bare ``#n`` means the bound project's item, and nothing
    else is narrowed: when every reference is a bare number the bound project frames
    them; when some name their own project (a version id, ``project#n``), the bare ones
    are qualified (``acme#3``) and no project is passed, so none narrows another."""
    item_refs = list(item_refs)
    given = hygiene.given(given)
    if given is not None:
        return project(binding, given), item_refs
    named = [r for r in item_refs if hygiene.given(r) is not None]
    bare = [refs.needs_project(r) for r in named]
    if binding is None or not any(bare):
        return None, item_refs
    if not binding.project:
        if binding.error:  # a bare #n needs the binding: say why it can't be read
            raise InvalidInput(binding.error)
        return None, item_refs  # the core asks for the project, in its words
    if all(bare):
        return binding.project, item_refs
    return None, [refs.qualified(r, binding.project) if hygiene.given(r) is not None else r
                  for r in item_refs]


def listing(binding: Binding, given: str | None, filters: Iterable[str]) -> str | None:
    """The project a ``list`` acts on: the one named, else (a filter given) the bound
    one, else None: ``list()`` with nothing else lists the projects."""
    given = hygiene.given(given)
    if given is not None and given.strip() != HERE:
        return given
    filters = list(filters)
    if given is None and not filters:
        return None
    try:
        return project(binding, given)
    except InvalidInput as e:
        if filters:
            raise InvalidInput(f"{', '.join(filters)} need{'s' if len(filters) == 1 else ''} "
                               f"a project: {e}") from None
        raise


def write(folder: Path, project_slug: str) -> Path:
    """Bind ``folder`` (and everything under it) to a project."""
    target = folder / names.BINDING_FILE
    target.write_text(f"# The {names.APP} project this folder's memory belongs to.\n"
                      f'project = "{slugify(project_slug)}"\n', encoding="utf-8", newline="\n")
    return target
