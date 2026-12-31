"""The short names everything goes by: projects, areas, types and agents."""

from __future__ import annotations

import re

from .errors import InvalidInput

_SLUG_STRIP = re.compile(r"[^a-z0-9]+")

# A name becomes a path segment (the Markdown export writes <project>/<kind>/<type>/<n>.md,
# and Windows refuses a path past 260 characters by default) and is shown on every line
# that names it. Checked when a name is created.
MAX_NAME_CHARS = 64

# The niche an edit names to move an item out of every niche, to the whole project: the
# root of the niche paths. No niche can be called this (it slugifies to nothing).
PROJECT_WIDE = "/"


def slugify(text: str) -> str:
    slug = _SLUG_STRIP.sub("-", text.strip().lower()).strip("-")
    if not slug:
        raise InvalidInput(f"cannot derive a slug from {text!r}")
    return slug


def slugify_agent(text: str) -> str:
    """Canonical handle for a named agent (lowercase ``[a-z0-9][a-z0-9-]*``, at most
    ``MAX_NAME_CHARS`` characters). Safe in SQL, TOML, JSON, shells, YAML front matter
    and provenance tags."""
    slug = _SLUG_STRIP.sub("-", text.strip().lower()).strip("-")
    if not slug:
        raise InvalidInput(
            f"{text!r} is not a valid agent handle (use lowercase letters, digits and "
            f"hyphens, at most {MAX_NAME_CHARS} chars)"
        )
    if len(slug) > MAX_NAME_CHARS:
        raise InvalidInput(
            f"an agent handle may have at most {MAX_NAME_CHARS} characters; "
            f"{slug[:20]}... has {len(slug)}"
        )
    return slug


def slugify_path(path: str) -> str:
    """A niche is a '/'-separated path (e.g. 'gtm/reddit'), so one project can nest
    areas -> activities to any depth. Each segment is slugified independently."""
    segs = [slugify(s) for s in path.split("/") if s.strip()]
    if not segs:
        raise InvalidInput(f"cannot derive an area from {path!r}")
    return "/".join(segs)


def validate_niche_path(path: str) -> str:
    """Canonical niche path validated against per-segment length limits (``MAX_NAME_CHARS``),
    used when pinning a default area at install or startup."""
    if path.strip() == PROJECT_WIDE:
        raise InvalidInput(
            f"{PROJECT_WIDE!r} is project-wide; omit --area to leave the default project-wide"
        )
    slug = slugify_path(path)
    check_new(slug, "area")
    return slug


def ancestor_paths(path: str) -> list[str]:
    """['gtm'] for 'gtm/reddit'; [] for 'gtm'. Excludes the path itself."""
    segs = slugify_path(path).split("/")
    return ["/".join(segs[:i]) for i in range(1, len(segs))]


def check_new(slug: str, what: str) -> None:
    long = next((s for s in slug.split("/") if len(s) > MAX_NAME_CHARS), None)
    if long is not None:
        raise InvalidInput(f"the name of a new {what} may have at most {MAX_NAME_CHARS} characters "
                           f"(per '/' part); {long[:20]}... has {len(long)}")
