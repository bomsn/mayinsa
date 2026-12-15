"""The names this product shows the outside world, in one place: a rename is a change to
this file plus the package folder and its entry points (pyproject.toml), not a search.

Settings carry no product prefix (DATABASE_URL, DOMAIN, ...): a server reads them from
its own environment and .env, a local client from its data folder's config.env. Only
the two settings that live in a user's shell, beside every other program's variables,
carry the product's name (a bare PROJECT would bind memory to whatever another tool
exported), the way CODEX_HOME and CLAUDE_CONFIG_DIR do.
"""

from __future__ import annotations

# The command, the installed distribution, the MCP server's name, the folder under the
# user's data directory, the root of the loggers, and the Redis key namespace.
APP = "mayinsa"
# The name on pages a person reads (sign-in, consent, the dashboard).
DISPLAY_NAME = "Mayinsa"

# Names earlier builds wrote into files that must still be read: an export taken before
# the rename stays importable (a backup is kept for years), and a Markdown tree it wrote
# is still recognised as the export's own. Never written.
FORMER_APPS = ("foreground",)

# A project binding: the file a local client looks for in its working directory and
# every parent, naming the project that directory's work belongs to.
BINDING_FILE = f".{APP}.toml"

# The local store and its settings, inside the data directory.
DATABASE_FILE = "memory.db"
CONFIG_FILE = "config.env"

# Settings only the process environment can give (they say where the files are, or
# which project a client works in): the shell's, so they carry the product's name.
ENV_PREFIX = APP.upper() + "_"
DATA_DIR_ENV = ENV_PREFIX + "DATA_DIR"
PROJECT_ENV = ENV_PREFIX + "PROJECT"

# The actor a local process records: whoever runs it on this machine.
LOCAL_ACTOR = "local"


def release() -> str:
    """The installed release (MCP serverInfo.version, doctor, the HTTP app); a source
    checkout that was never installed reports 0.0.0."""
    import importlib.metadata

    try:
        return importlib.metadata.version(APP)
    except importlib.metadata.PackageNotFoundError:  # pragma: no cover - source checkout
        return "0.0.0"
