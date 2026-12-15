"""The core install (no extras) runs the whole local product: a child process in which
the extras' packages can't be imported (psycopg, fastapi, uvicorn's server use, redis,
bcrypt, the ML stack, and the two packages dropped as unused) binds a folder, writes,
reads, searches, diagnoses, exports and imports through the CLI, answers an MCP tool
call, and is told in words which extra adds what it doesn't have.

An import hook records every attempt to import one of those packages, so the test
proves the local path never even tries, rather than that it got lucky."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from mayinsa.names import APP, DATA_DIR_ENV, PROJECT_ENV

# What the extras bring (pyproject.toml), and what the core stopped declaring.
EXTRA_ONLY = ("psycopg", "psycopg_pool", "fastapi", "redis", "bcrypt", "multipart",
              "python_multipart", "pgvector", "sentence_transformers", "torch",
              "pydantic_settings", "dotenv")

CHILD = r'''
import importlib.abc, json, sys

class Blocked(importlib.abc.MetaPathFinder):
    """Refuses the extras' packages, as an install without them would, and records
    each attempt."""
    def __init__(self, names):
        self.names, self.attempts = set(names), []
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] in self.names:
            self.attempts.append(fullname)
            raise ModuleNotFoundError(f"No module named {fullname!r}", name=fullname)
        return None

blocked = Blocked(json.loads(sys.argv[1]))
sys.meta_path.insert(0, blocked)

from typer.testing import CliRunner
from mayinsa.interfaces.cli import app

runner = CliRunner()
out = {}
steps = [("bind", ["bind", "lightproj"], None),
         ("remember", ["remember", ".", "idea", "A light install keeps its ideas."], None),
         ("context", ["context"], None),
         ("list", ["list", "--kind", "item"], None),
         ("proposals", ["proposals"], None),
         ("board", ["board", "show"], None),
         ("handoff", ["handoff", "list"], None),
         ("search", ["search", ".", "light install"], None),
         ("get", ["get", "#1"], None),
         ("doctor", ["doctor"], None),
         ("hook", ["hook", "session-start"], None),
         ("install", ["install", "claude-code", "--dry-run", "--command", sys.argv[2]],
          {"CLAUDE_CONFIG_DIR": sys.argv[3]}),
         ("export", ["export", "-o", "light.jsonl"], None),
         ("import", ["import", "light.jsonl"], {"DATABASE_URL": "sqlite:///other.db"}),
         ("markdown", ["export", "--markdown", "tree"], None),
         ("serve", ["serve"], None),
         ("users", ["user", "list"], None),
         ("postgres", ["list"], {"DATABASE_URL": "postgresql://u:pw@127.0.0.1:1/x_test"})]
for name, args, env in steps:
    blocked.attempts = []
    event = '{"hook_event_name": "SessionStart", "source": "startup"}' if name == "hook" else None
    r = runner.invoke(app, args, env=env, input=event)
    out[name] = {"code": r.exit_code, "output": r.output, "attempts": list(blocked.attempts),
                 "error": repr(r.exception) if r.exception and r.exit_code not in (0, 1) else None}

import os
import anyio
from mayinsa import config
from mayinsa.interfaces.mcp_server import Local, Readiness, build_mcp
from mayinsa.local import binding

config.get_settings.cache_clear()  # each command above was its own process in real use
blocked.attempts = []
mcp = build_mcp(Local(locate=binding.find, ready=Readiness(lambda first: None)))
result = anyio.run(mcp.call_tool, "list", {"kind": "item"})
out["mcp"] = {"text": result.content[0].text, "is_error": bool(result.is_error),
              "tools": sorted(t.name for t in anyio.run(mcp.list_tools)),
              "attempts": list(blocked.attempts)}
os.environ["DATABASE_URL"] = "postgresql://u:pw@127.0.0.1:1/x_test"
config.get_settings.cache_clear()
from mcp.server.mcpserver.exceptions import ToolError
try:  # called directly, a tool error is raised (the request handler makes it isError)
    anyio.run(mcp.call_tool, "list", {"kind": "item"})
    out["mcp_postgres"] = {"text": "", "is_error": False}
except ToolError as e:
    out["mcp_postgres"] = {"text": str(e), "is_error": True}
print(json.dumps(out))
'''


def test_the_core_install_runs_the_local_product_and_names_each_missing_extra(tmp_path):
    work = tmp_path / "repo"
    (work / ".git").mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if k not in (
        "DATABASE_URL", PROJECT_ENV, "CLAUDE_PROJECT_DIR")}
    env.update({DATA_DIR_ENV: str(tmp_path / "data"), "PYTHONIOENCODING": "utf-8"})
    command = Path(sys.executable).parent / (f"{APP}.exe" if sys.platform == "win32" else APP)
    claude = tmp_path / "claude"
    claude.mkdir()
    r = subprocess.run([sys.executable, "-c", CHILD, json.dumps(EXTRA_ONLY), str(command),
                        str(claude)], cwd=work, env=env, capture_output=True, text=True,
                       encoding="utf-8", timeout=300)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout.strip().splitlines()[-1])
    for name in ("bind", "remember", "context", "list", "proposals", "board", "handoff",
                 "search", "get", "doctor", "hook", "install", "export", "import", "markdown"):
        step = out[name]
        assert (step["code"], step["error"], step["attempts"]) == (0, None, []), (name, step)
    assert out["remember"]["output"].startswith("stored #1 ")
    assert out["export"]["output"].startswith("exported 2 project(s) (global, lightproj): 1 versions")
    assert "  lightproj  created   1 items (1 versions)" in out["import"]["output"]
    assert out["markdown"]["output"].startswith("wrote tree (lightproj: ")
    assert out["get"]["output"].startswith("#1 idea (item) open in lightproj")
    assert out["hook"]["output"].startswith(f"Memory ({APP}) for project lightproj, bound "
                                            "by ")
    assert f"memory server {APP} (user scope): added" in out["install"]["output"]
    assert "dry run: nothing was written" in out["install"]["output"]
    assert "A light install keeps its ideas." in out["search"]["output"]
    assert out["mcp"]["attempts"] == [] and not out["mcp"]["is_error"]
    assert out["mcp"]["text"].startswith("Items in lightproj: 1 in all")
    # the nine tools and nothing else: the deprecated aliases are the hosted server's
    assert {"context", "remember", "update", "list", "search_memory", "get", "forget",
            "board", "handoff"} == set(out["mcp"]["tools"])

    # what this install can't do is said, with the extra that adds it
    def said(step: str, extra: str, missing: str, what: str) -> None:
        got = out[step]
        assert got["code"] == 1 and got["error"] is None, (step, got)
        assert (f"{what} needs the '{extra}' extra, which this install doesn't have (no "
                f"{missing}): pip install \"{APP}[{extra}]\"") in got[
            "output"], (step, got["output"])
        assert got["attempts"] and got["attempts"][0] == missing, (step, got["attempts"])
        assert "Traceback" not in got["output"]

    assert out["mcp_postgres"]["is_error"] and (
        "MissingExtra: a Postgres store needs the 'postgres' extra") in out["mcp_postgres"]["text"]
    said("serve", "server", "fastapi", f"{APP} serve")
    said("users", "server", "bcrypt", "user accounts")
    said("postgres", "postgres", "psycopg", "a Postgres store")
    assert "pw" not in out["postgres"]["output"].replace("pip", "")
