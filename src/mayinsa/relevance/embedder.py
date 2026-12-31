"""Local embedder (opt-in only). Imported lazily so the base install never pulls torch.

Used solely by the pgvector backend and the embed worker. Calls sentence-transformers
directly without introducing an LLM into the write path.
"""

from __future__ import annotations

from functools import lru_cache


@lru_cache(maxsize=2)
def _model(name: str):
    # Import here so importing this module doesn't require sentence-transformers unless used.
    from sentence_transformers import SentenceTransformer

    return SentenceTransformer(name)


def load(model: str) -> None:
    """Reads the model into memory, which takes seconds. Raises when it can't be had."""
    _model(model)


def vector_of(model: str, text: str) -> str:
    """The meaning of a text, spelled as Postgres reads a vector."""
    [vector] = _model(model).encode([text], normalize_embeddings=True, convert_to_numpy=True,
                                    show_progress_bar=False)
    return "[" + ",".join(f"{x:.7f}" for x in vector.tolist()) + "]"
