"""Push-first, deterministic memory service for AI agents (its public names: names.py).

Interfaces (MCP, HTTP, CLI) are thin shells over one shared core in ``core``.
No LLM is used anywhere in the read or write path — all intelligence is structural.
"""

__version__ = "0.2.0"
