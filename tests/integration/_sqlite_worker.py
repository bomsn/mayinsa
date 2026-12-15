"""Entry point for the multi-process SQLite test. Its own module because a spawned child
(Windows' only start method) imports the target by name; it inherits DATABASE_URL."""

from __future__ import annotations


def contend(project: str, worker: int, rounds: int, out) -> None:
    from mayinsa.core import service

    errors: list[str] = []
    updates = 0
    for i in range(rounds):
        try:
            r = service.remember(project=project, niche=None, type="idea",
                                 content=f"Worker {worker} idea {i}: a distinct backlog entry "
                                         f"about pricing tiers number {worker * 1000 + i}.")
            if r.status.value != "stored":
                errors.append(f"idea {worker}/{i}: {r.status.value} {r.reason}")
            r = service.remember(project=project, niche=None, type="rule",
                                 content=f"Posting window set by worker {worker} round {i}.",
                                 metadata={"topic": "posting window"})
            if r.status.value not in ("stored", "updated"):
                errors.append(f"rule {worker}/{i}: {r.status.value} {r.reason}")
            else:
                updates += 1
            service.update("#1", project=project,
                           status="parked" if (worker + i) % 2 else "open")
            service.list_items(project, kind="item", budget=500)
        except Exception as exc:  # noqa: BLE001 - reported to the parent, not raised
            errors.append(f"{worker}/{i}: {type(exc).__name__}: {exc}")
    out.put((errors, updates))
