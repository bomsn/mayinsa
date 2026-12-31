"""Where one setting is read from, and as what. The order is told in config.py."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from typing import Any

from . import names
from .env_file import parse_env_file

_TRUE = {"1", "true", "yes", "on", "y", "t"}
_FALSE = {"0", "false", "no", "off", "n", "f", ""}

# Where a setting came from, when it came from the process environment.
PROCESS_ENV = "the process environment"

# A server's own settings file instead of the working folder's .env.
ENV_FILE_ENV = "ENV_FILE"


class Resolver:
    """Applies the precedence for each key (config.py): a server's
    environment before its own .env, a local client's config.env before the
    environment. ``env`` is the process environment unless another is given (what a
    process started with that environment would resolve)."""

    def __init__(self, local: bool = False, env: Mapping[str, str] | None = None) -> None:
        self.local = local
        self.env = os.environ if env is None else env
        self.data_dir = None
        self.data_dir_error: str | None = None
        own_path: str | None
        if local:
            from .local.paths import data_dir

            try:
                self.data_dir = data_dir(self.env)
            except RuntimeError as e:  # no home folder (an image's uid without one)
                self.data_dir_error = str(e)
            # the data folder's file, always: the folder itself moves with DATA_DIR_ENV
            own_path = (str(self.data_dir.path / names.CONFIG_FILE) if self.data_dir
                        else None)
        else:
            own_path = self.env.get(ENV_FILE_ENV) or ".env"
        self._own = parse_env_file(own_path) if own_path else {}
        self.own_path = own_path
        self.read: set[str] = set()  # every key a setting was looked up by
        self.problems: list[str] = []

    def _unusable(self, key: str, value: str, wanted: str, default: object) -> None:
        self.problems.append(f"{key}={value!r} (from {self.source(key)}) is not {wanted}; "
                             f"using the default, {default}")

    def unread_own_keys(self) -> list[str]:
        """Keys in a local client's config.env that no setting reads (a misspelling, or
        one only the environment can carry). The file is this product's alone, so every
        key in it is meant as a setting."""
        return sorted(k for k in self._own if k not in self.read)

    def _from_env(self, key: str) -> str | None:
        value = self.env.get(key)
        return value if value else None

    def get(self, key: str, default: str | None = None) -> str | None:
        self.read.add(key)
        own_val = self._own.get(key) or None  # an empty value names nothing
        if self.local:
            return own_val or self._from_env(key) or default
        return self._from_env(key) or own_val or default

    def source(self, key: str) -> str | None:
        """Where ``get(key)`` found its value (None: nowhere, the default applies)."""
        in_own = self.own_path if self._own.get(key) else None
        in_env = PROCESS_ENV if self._from_env(key) else None
        return (in_own or in_env) if self.local else (in_env or in_own)

    def get_bool(self, key: str, default: bool = False) -> bool:
        val = self.get(key)
        if val is None:
            return default
        word = val.strip().lower()
        if word not in _TRUE and word not in _FALSE:
            # read as off, and said: a switch that turned itself on because of a typo could
            # open sign-up
            self.problems.append(f"{key}={val!r} (from {self.source(key)}) is not on or off "
                                 "(true/false, yes/no, 1/0); reading it as off")
        return word in _TRUE

    def get_int(self, key: str, default: int) -> int:
        return self._number(key, default, int, "a whole number")

    def get_float(self, key: str, default: float) -> float:
        return self._number(key, default, float, "a number")

    def _number(self, key: str, default: Any, read: Callable[[str], Any], what: str) -> Any:
        val = self.get(key)
        if val is None or val == "":
            return default
        try:
            return read(val)
        except ValueError:
            self._unusable(key, val, what, default)
            return default
