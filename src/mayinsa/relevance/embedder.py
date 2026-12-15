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


class LocalEmbedder:
    def __init__(self, model: str, dim: int) -> None:
        self.model_name = model
        self.dim = dim

    def embed(self, texts: list[str]) -> list[list[float]]:
        vectors = _model(self.model_name).encode(
            texts, normalize_embeddings=True, convert_to_numpy=True
        )
        return [v.tolist() for v in vectors]

    def embed_one(self, text: str) -> list[float]:
        return self.embed([text])[0]


def to_pgvector_literal(vec: list[float]) -> str:
    return "[" + ",".join(f"{x:.7f}" for x in vec) + "]"
