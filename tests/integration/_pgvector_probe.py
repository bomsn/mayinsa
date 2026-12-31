"""Run in its own process against a database migrated with the opt-in pgvector step.

Only the external model (sentence-transformers, an optional ML dependency) is replaced,
by a deterministic one: the worker, the backend, its SQL and the rank fusion run for real.
Prints one JSON line with the search results the test asserts on.
"""

from __future__ import annotations

import json

from mayinsa.core import service
from mayinsa.relevance import embedder
from mayinsa.workers import embed_worker

_DIM = 384
_TOPICS = [{"kafka", "bus"}, {"oven", "stove"}, {"refunds", "money"}]


class _Model:
    """One direction for each topic, and one more for a text about none of them."""

    def encode(self, texts, **_):
        out = []
        for text in texts:
            words = set(text.lower().strip(".").split())
            about = [float(bool(words & topic)) for topic in _TOPICS]
            out.append(_Vec([*about, float(not any(about)), *[0.0] * (_DIM - len(_TOPICS) - 1)]))
        return out


class _Vec(list):
    def tolist(self):
        return list(self)


def _no_model(name):
    raise OSError("the model can't be had")


def _found(where, query, **narrowed):
    return [e.item for e in service.search(where, query, **narrowed).entries]


# Saved while there is no model: the worker gives up on the pass, and on nothing in it.
embedder._model = _no_model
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
kitchen = service.remember(project=project, niche=None, type="idea",
                           content="The oven needs twenty minutes to heat up.")
service.create_project("vec-other")
service.create_type("vec-other", "idea", kind="item")
service.remember(project="vec-other", niche=None, type="idea", content="A second oven is on order.")

words_alone = _found(project, "stove")
try:
    embed_worker.run_once()
    gave_up = False
except OSError:
    gave_up = True
embedder._model = lambda name: _Model()
result = {
    "expected_open": saved[2].item,
    "expected_done": sorted(s.item for s in saved[:2]),
    "gave_up": gave_up,
    "words_alone": words_alone,
    "worked_on": [embed_worker.run_once(), embed_worker.run_once()],
    "stove": _found(project, "stove"),
    "oven": kitchen.item,
    "about_nothing_here": _found(project, "scarf"),
}
result["open"] = _found(project, "kafka bus ingestion", status="open")
result["done"] = sorted(_found(project, "kafka bus ingestion", status="done"))
print(json.dumps(result))
