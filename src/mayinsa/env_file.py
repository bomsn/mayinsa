"""Reading a settings file (.env, config.env) without a dependency."""

from __future__ import annotations

import os
from pathlib import Path


class SettingsError(RuntimeError):
    """The settings can't be read; the message names the file or setting and the fix."""


def _env_text(p: Path) -> str:
    """A settings file as Windows editors write it, too: UTF-8 with or without a BOM
    (PowerShell's Set-Content -Encoding UTF8) or UTF-16 (PowerShell 5.1's `>`). A BOM
    left in place would hide the first setting; any other encoding is refused in words."""
    data = p.read_bytes()
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        raise SettingsError(f"{p} is not UTF-8 text ({e.reason} at byte {e.start}); save it "
                            "as UTF-8") from None


def parse_env_file(path: str | os.PathLike[str]) -> dict[str, str]:
    """Minimal, dependency-free .env parser. Ignores blanks/comments, strips quotes."""
    result: dict[str, str] = {}
    p = Path(path)
    try:
        if not p.is_file():
            return result
        text = _env_text(p)
    except OSError as e:  # a folder or file this user can't read: said, never a traceback
        raise SettingsError(f"{p} can't be read ({e.strerror or e}); make it readable for "
                            "this user, or move the settings it holds") from None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.startswith("export "):  # a shell-style .env (`export KEY=value`)
            key = key[len("export "):].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            result[key] = value
    return result
