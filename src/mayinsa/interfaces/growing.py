"""Serve with fewer processes than the server will end up with.

During a deploy two releases run side by side. On a small server the new one starts with
one process and is given the others when the old one has stopped: uvicorn's supervisor
adds a process for each SIGTTIN it receives. `uvicorn --workers 1` starts without a
supervisor and could never grow, which is the only reason this module exists.
"""

from __future__ import annotations

import argparse
import sys

import uvicorn
from uvicorn.supervisors import Multiprocess

STOP_WITHIN_SECONDS = 25  # as docker/entrypoint.sh gives uvicorn; docker kills after 30


def config(argv: list[str]) -> uvicorn.Config:
    parser = argparse.ArgumentParser(description="Serve, ready to be given more processes.")
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--workers", type=int, required=True)
    parser.add_argument("--limit-concurrency", type=int, required=True)
    parser.add_argument("--forwarded-allow-ips", required=True)
    given = parser.parse_args(argv)
    return uvicorn.Config(
        "mayinsa.interfaces.http_api:app", host=given.host, port=given.port,
        workers=given.workers, limit_concurrency=given.limit_concurrency, proxy_headers=True,
        forwarded_allow_ips=given.forwarded_allow_ips,
        timeout_graceful_shutdown=STOP_WITHIN_SECONDS)


def main() -> None:
    settings = config(sys.argv[1:])
    Multiprocess(settings, sockets=[settings.bind_socket()]).run()


if __name__ == "__main__":
    main()
