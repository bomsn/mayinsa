"""What an install pulls in. The core install is the local product (stdio MCP, the CLI,
a SQLite file) and nothing more; the server's web stack, the database driver and the
embeddings live in extras. And no model SDK enters anywhere: there is no LLM in the
read or write path, and this makes that a check."""

from __future__ import annotations

import ast
import re
import tomllib
from pathlib import Path

from mayinsa.names import APP

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src" / APP
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]

# Packages that call or run a language model (an API SDK, an agent framework, a model
# runtime). sentence-transformers is the opt-in embeddings layer: allowed only in its
# extra, and imported only by relevance/embedder.py.
MODEL_PACKAGES = {"openai", "anthropic", "google-generativeai", "google-genai", "cohere",
                  "mistralai", "litellm", "langchain", "langchain-core", "llama-index",
                  "transformers", "torch", "vllm", "ollama", "groq", "together",
                  "sentence-transformers"}
EMBEDDINGS_ONLY = {"sentence-transformers"}
MODEL_MODULES = {"openai", "anthropic", "google.generativeai", "google.genai", "cohere",
                 "mistralai", "litellm", "langchain", "langchain_core", "llama_index",
                 "transformers", "torch", "vllm", "ollama", "groq", "together",
                 "sentence_transformers"}


def _name(requirement: str) -> str:
    return re.split(r"[\s\[<>=!~;]", requirement, maxsplit=1)[0].lower().replace("_", "-")


def test_the_core_install_is_the_local_product_only():
    assert sorted(_name(r) for r in PROJECT["dependencies"]) == ["anyio", "mcp", "pydantic",
                                                                 "typer"]
    extras = PROJECT["optional-dependencies"]
    assert "psycopg" in {_name(r) for r in extras["postgres"]}
    server = {_name(r) for r in extras["server"]}
    assert {"fastapi", "python-multipart", "uvicorn", "redis", "pyjwt", "bcrypt"} <= server
    assert f"{APP}[postgres]" in extras["server"]  # the server keeps its state there


def test_no_model_sdk_enters_any_dependency():
    for extra, requirements in [("core", PROJECT["dependencies"]),
                                *PROJECT["optional-dependencies"].items()]:
        names = {_name(r) for r in requirements}
        allowed = EMBEDDINGS_ONLY if extra == "pgvector" else set()
        assert names & (MODEL_PACKAGES - allowed) == set(), extra


# Calls that import a module named by a string: the standard ones and this package's own.
_STRING_IMPORTS = {"import_module", "__import__", "need"}


def _imports(path: Path) -> set[str]:
    """Every module a file imports: statements anywhere in it, and calls that import
    by name (importlib.import_module("x"), __import__("x"), extras.need("x", ...))."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.add(node.module)
        elif isinstance(node, ast.Call) and node.args:
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            first = node.args[0]
            if name in _STRING_IMPORTS and isinstance(first, ast.Constant) and isinstance(
                    first.value, str):
                found.add(first.value)
    return found


# The extras' packages, which a module the local path loads must not import at load time.
EXTRA_MODULES = {"psycopg", "psycopg_pool", "fastapi", "redis", "bcrypt", "multipart",
                 "python_multipart", "pgvector", "sentence_transformers", "torch",
                 "cryptography"}
# Modules only the server (or the opt-in layers) loads: they may import an extra's package
# at the top. Everything else is on the local path.
SERVER_ONLY = {"interfaces/http_api.py", "interfaces/browser_headers.py", "interfaces/oauth.py",
               "interfaces/account_pages.py", "interfaces/sessions.py", "interfaces/web_pages.py",
               "interfaces/readiness.py", "interfaces/http_calls.py",
               "interfaces/lifespan.py", "interfaces/oauth_pages.py", "interfaces/oauth_discovery.py",
               "interfaces/oauth_register.py", "interfaces/oauth_question.py",
               "interfaces/oauth_tokens.py",
               "interfaces/entrance.py", "interfaces/closed_door.py",
               "core/accounts.py", "core/account_end.py", "core/oauth_state.py", "store/postgres.py",
               "store/postgres_words.py",
               "relevance/base.py", "relevance/pg_text.py", "relevance/pgvector.py",
               "relevance/embedder.py", "workers/embed_worker.py"}


def _load_time_imports(path: Path) -> set[str]:
    """Modules a file imports when it is imported: module-level statements, outside any
    function and outside an `if TYPE_CHECKING:` block."""
    found: set[str] = set()

    def visit(body: list[ast.stmt]) -> None:
        for node in body:
            if isinstance(node, ast.Import):
                found.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                found.add(node.module)
            elif isinstance(node, ast.If):
                test = node.test
                type_checking = (getattr(test, "id", None) == "TYPE_CHECKING"
                                 or getattr(test, "attr", None) == "TYPE_CHECKING")
                if not type_checking:
                    visit(node.body)
                visit(node.orelse)
            elif isinstance(node, (ast.Try, ast.With)):
                visit(node.body)
                for handler in getattr(node, "handlers", []):
                    visit(handler.body)
                visit(getattr(node, "orelse", []))
                visit(getattr(node, "finalbody", []))

    visit(ast.parse(path.read_text(encoding="utf-8")).body)
    return found


def test_the_local_path_never_imports_an_extra_when_it_loads():
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        if rel in SERVER_ONLY:
            continue
        loaded = {m for m in _load_time_imports(path) if m.split(".")[0] in EXTRA_MODULES}
        assert loaded == set(), (rel, loaded)
    assert all((SRC / rel).is_file() for rel in SERVER_ONLY)  # the list names real files


def test_no_code_imports_a_model_package_but_the_opt_in_embedder():
    embedder = SRC / "relevance" / "embedder.py"
    for path in SRC.rglob("*.py"):
        modules = {m for m in _imports(path)
                   if any(m == x or m.startswith(x + ".") for x in MODEL_MODULES)}
        if path == embedder:
            assert modules <= {"sentence_transformers"}, modules
        else:
            assert modules == set(), (path.relative_to(SRC), modules)
