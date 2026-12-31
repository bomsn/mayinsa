"""What a person does to areas: adding one, renaming it, moving it under another."""

from __future__ import annotations

from pydantic import BaseModel

from ..store import ReadTx, WriteTx, get_store
from . import taxonomy, versions
from .areas import make, require_niche_row
from .errors import InvalidInput
from .slugs import PROJECT_WIDE, check_new, slugify


class Area(BaseModel):
    slug: str
    title: str


def add(project: str, title: str, *, above: str | None = None) -> Area:
    """A new area with the words a person gave it. Its name may be one another area had
    before: from now on it leads here."""
    store = get_store()

    def once() -> Area:
        with store.write() as tx:
            project_id = taxonomy.require_project_row(tx, project)["id"]
            tx.hold_niches(project_id)
            path = _path(slugify(title), _above(tx, project_id, above))
            _refuse_if_taken(tx, project_id, path)
            tx.title_niche(make(tx, project_id, path)["id"], title)
            return Area(slug=path, title=title)

    return versions.with_retries(store, once)


def change(project: str, path: str, *, title: str | None = None,
           above: str | None = None) -> Area:
    """Rename an area (``title``) and move it under another one (``above``; "/" makes it a top
    area). Everything in it and below it goes along."""
    store = get_store()

    def once() -> Area:
        with store.write() as tx:
            project_id = taxonomy.require_project_row(tx, project)["id"]
            tx.hold_niches(project_id, to_move=True)
            area = require_niche_row(tx, project_id, path)
            was, _, name = area["slug"].rpartition("/")
            under = _above(tx, project_id, above) if above is not None else (was or None)
            to = _path(slugify(title) if title is not None else name, under)
            if to != area["slug"]:
                _move(tx, project_id, area["slug"], to)
            if title is not None:
                tx.title_niche(area["id"], title)
            return Area(slug=to, title=title or area["title"] or name)

    return versions.with_retries(store, once)


def _above(tx: ReadTx, project_id: str, path: str | None) -> str | None:
    if path is None or path.strip() == PROJECT_WIDE:
        return None
    return require_niche_row(tx, project_id, path)["slug"]


def _path(name: str, above: str | None) -> str:
    check_new(name, "area")
    return f"{above}/{name}" if above else name


def _refuse_if_taken(tx: ReadTx, project_id: str, path: str) -> None:
    if tx.niche(project_id, path):
        raise InvalidInput("This project already has an area with this name.")


def _move(tx: WriteTx, project_id: str, was: str, to: str) -> None:
    if to.startswith(f"{was}/"):
        raise InvalidInput("An area can't be moved inside itself.")
    _refuse_if_taken(tx, project_id, to)
    moving = tx.niche_subtree(project_id, was)
    left = {r["slug"] for r in moving}
    others = [r for r in tx.renamed_niches(project_id) if r["slug"] not in left]
    above = to.rpartition("/")[0]
    parent = tx.niche(project_id, above)["id"] if above else None
    ids: dict[str, str] = {}
    for r in moving:
        path = to + r["slug"][len(was):]
        up = ids[path.rpartition("/")[0]] if ids else parent
        tx.place_niche(r["id"], path, up)
        tx.set_old_paths(r["id"], [p for p in dict.fromkeys((*r["old_paths"], r["slug"]))
                                   if p != path])
        ids[path] = r["id"]
    for other in others:  # each old path leads to one area: the one that had it last
        if left & set(other["old_paths"]):
            tx.set_old_paths(other["id"], [p for p in other["old_paths"] if p not in left])
