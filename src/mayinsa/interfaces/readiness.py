"""Two questions about this process: is it alive, and can it serve a request right now?

`GET /health` says it is alive and asks nothing else, so a database that is away never
gets a healthy app restarted. `GET /ready` asks: it is what a deploy waits for before a
new release gets any traffic. `GET /status` adds how the last hours went, which is what
`deploy/watch.py` asks every minute. Both answer on the server itself and nowhere else:
what came through a proxy gets the 404 any unknown address gets.
"""

from __future__ import annotations

import logging
import os
import sqlite3

import psycopg
from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from .. import ratelimit
from ..config import get_settings
from ..core import faults, timings
from ..migrate import schema_levels

logger = logging.getLogger(__name__)
router = APIRouter()

OK = "ok"
UNAVAILABLE = "unavailable"


def _database() -> str:
    try:
        level, shipped = schema_levels()
    except (psycopg.Error, sqlite3.Error, OSError) as e:
        faults.report(faults.Fault.DATABASE_AWAY, e)
        return UNAVAILABLE
    if level < shipped:
        logger.warning("not ready: the database is at schema level %d, this release needs %d",
                       level, shipped)
        return "migrations pending"
    return OK


def _redis() -> str:
    """Reported, not required: every use of Redis carries on without it."""
    if not get_settings().redis_url:
        return "not used"
    return OK if ratelimit.reachable() else UNAVAILABLE


def check() -> tuple[bool, dict[str, str]]:
    database = _database()
    ready = database == OK
    # Written into the image when it is built, so it is no setting: deploy.sh compares it.
    return ready, {"status": OK if ready else UNAVAILABLE,
                   "release": os.environ.get("RELEASE") or "unknown",
                   "database": database, "redis": _redis()}


@router.get("/health")
async def health() -> dict[str, str]:
    # Unauthenticated, so it says nothing about the settings or the domain.
    return {"status": OK}


def _only_on_the_server_itself(request: Request) -> None:
    if "x-forwarded-for" in request.headers or "cf-connecting-ip" in request.headers:
        raise HTTPException(404, "Not Found")


@router.get("/ready", include_in_schema=False)
async def ready(request: Request) -> JSONResponse:
    _only_on_the_server_itself(request)
    is_ready, report = await run_in_threadpool(check)
    return JSONResponse(report, status_code=200 if is_ready else 503)


def _status() -> tuple[bool, dict]:
    is_ready, report = check()
    hours = None  # unknown, which is not the same as nothing went wrong
    if is_ready and not get_settings().uses_sqlite:
        hours = {hour: {**counts, "faults": {}} for hour, counts in timings.by_hour(2).items()}
        for hour, by_name in faults.by_hour(2).items():
            hours.setdefault(hour, {"calls": 0, "failed": 0, "slow": 0})["faults"] = by_name
    return is_ready, {**report, "hours": hours}


@router.get("/status", include_in_schema=False)
async def status(request: Request) -> JSONResponse:
    _only_on_the_server_itself(request)
    is_ready, report = await run_in_threadpool(_status)
    return JSONResponse(report, status_code=200 if is_ready else 503)
