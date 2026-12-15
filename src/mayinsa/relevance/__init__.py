"""Pluggable relevance/drift layer.

pg_text (default) is deterministic and ML-free (pg_trgm + full-text). pgvector is
an opt-in add-on that calls an embedder directly (NOT mem0) and hybrid-merges with
pg_text. The core depends only on the RelevanceBackend protocol, so it is fully
unit-testable without any ML dependency installed.
"""
