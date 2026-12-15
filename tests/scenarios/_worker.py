"""Entry point for the multi-process scenario. Lives in its own module because a spawned
child process (Windows' only start method) must import the target by name."""

from __future__ import annotations


def write_batch(project: str, distinct: list[str], shared: list[str], out) -> None:
    from tests.scenarios.adapter import Memory

    m, errors = Memory(project), []
    for text in distinct + shared:
        try:
            r = m.save("note", text)
            if r.status == "rejected":
                errors.append(f"rejected: {r.reason}")
        except Exception as exc:  # noqa: BLE001 - reported to the parent, not raised
            errors.append(repr(exc))
    out.put(errors)
