"""Entry point for the local-startup process test: a spawned child imports its target by
name, so it lives in its own module. Each child is a local client starting on its own,
with nothing but a data directory (no DATABASE_URL), as on a fresh machine."""

from __future__ import annotations


def start(data_dir: str, ready, go, out) -> None:
    import os

    from mayinsa import names

    os.environ.pop("DATABASE_URL", None)
    os.environ[names.DATA_DIR_ENV] = data_dir
    try:
        from mayinsa import config
        from mayinsa.local import startup

        config.enter_local_mode()
        ready.put(os.getpid())  # imported and waiting: all start the moment go is set
        go.wait(60)
        done = startup.prepare()
        out.put({"pid": os.getpid(), "database": done.database, "applied": done.applied,
                 "data_steps": [r["status"] for r in done.data_steps],
                 "problems": done.problems, "error": None})
    except Exception as exc:  # noqa: BLE001 - reported to the parent, not raised
        out.put({"pid": os.getpid(), "error": f"{type(exc).__name__}: {exc}"})
