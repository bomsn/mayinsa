"""Run in its own process against a database migrated with the opt-in pgvector step.

Only the external model (sentence-transformers, an optional ML dependency) is replaced,
by a deterministic one: the backend, its SQL and the rank fusion run for real.
Prints one JSON line with the search results the test asserts on.
"""

from __future__ import annotations

import hashlib
import json

from mayinsa.core import service
from mayinsa.db import tx
from mayinsa.relevance import embedder

_DIM = 384


class _Model:
    def encode(self, texts, **_):
        out = []
        for t in texts:
            seed = hashlib.sha256(" ".join(sorted(set(t.lower().split()))).encode()).digest()
            out.append(_Vec([((seed[i % 32] + i) % 17) / 17.0 + 0.01 for i in range(_DIM)]))
        return out


class _Vec(list):
    def tolist(self):
        return list(self)


embedder._model = lambda name: _Model()

project = "vec-status"
service.create_project(project)
service.create_type(project, "idea", kind="item")
# distinct ideas (one-word variants would dedup into a single item)
texts = ["Move billing ingestion onto the kafka bus before the March freeze.",
         "Replay webhook failures nightly from a kafka dead-letter topic.",
         "Benchmark kafka consumer lag on the analytics export pipeline."]
saved = [service.remember(project=project, niche=None, type="idea", content=t) for t in texts]
assert len({s.item for s in saved}) == 3, [s.status for s in saved]
service.update(saved[0].item, project=project, status="done")
service.update(saved[1].item, project=project, status="done")
model = embedder.LocalEmbedder("stub", _DIM)
with tx() as cur:
    cur.execute("SELECT m.id::text AS id, m.content FROM fg_memories m JOIN fg_projects p "
                "ON p.id = m.project_id WHERE p.slug = %s AND m.expired_at IS NULL", (project,))
    for row in cur.fetchall():
        cur.execute("INSERT INTO fg_embeddings (memory_id, model, embedding) VALUES (%s, 'stub', %s)",
                    (row["id"], embedder.to_pgvector_literal(model.embed_one(row["content"]))))

result = {
    "open": [e.item for e in service.search(project, "kafka bus ingestion", status="open").entries],
    "done": sorted(e.item for e in service.search(project, "kafka bus ingestion",
                                                   status="done").entries),
    "expected_open": saved[2].item,
    "expected_done": sorted(s.item for s in saved[:2]),
}
print(json.dumps(result))
