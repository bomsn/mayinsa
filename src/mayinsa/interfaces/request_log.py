"""Every request passes here first and last: its id, its line in the log, its timing, and
what is answered when something failed on the way."""

from __future__ import annotations

import logging
import re
import secrets

from starlette.requests import ClientDisconnect

from .. import metering, names
from ..core import faults, timings
from ..logging_cfg import request_id_var
from . import notices
from .browser_headers import kept_by_nobody

logger = logging.getLogger(names.APP)

# Asked every few seconds by the server's own checks: kept out of the timings and errors,
# or they would vouch for a server that fails everybody else.
_OWN_CHECKS = frozenset({"/health", "/ready", "/status"})
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


class AnswerCutShort(RuntimeError):
    """The answer had begun when something failed, so the connection is closed instead."""


class RequestLogMiddleware:
    """Propagate a safe X-Request-ID and emit concise request logs without buffering bodies.

    The log names the route and never the address, which can hold a project's name or the
    token of a password link. A failure ends here as well: left to the web server, it would
    be written to its log with the text the database repeats in its errors.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = dict(scope.get("headers") or [])
        raw_rid = headers.get(b"x-request-id", b"").decode("latin1").strip()
        req_id = raw_rid if _REQUEST_ID_RE.match(raw_rid) else secrets.token_hex(8)
        token = request_id_var.set(req_id)
        send = kept_by_nobody(scope, send)
        status: int | None = None  # None until an answer has begun
        listening = False  # a stream an app keeps open for hours says nothing about speed

        async def send_with_rid(message):
            nonlocal status, listening
            if message["type"] == "http.response.start":
                status = int(message.get("status", 200))
                listening = scope.get("method") == "GET" and any(
                    k.lower() == b"content-type" and v.startswith(b"text/event-stream")
                    for k, v in message.get("headers", []))
                hdrs = [(k, v) for k, v in message.get("headers", []) if k.lower() != b"x-request-id"]
                hdrs.append((b"x-request-id", req_id.encode("ascii")))
                message["headers"] = hdrs
            await send(message)

        with metering.metered(scope) as meter:
            try:
                await self.app(scope, receive, send_with_rid)
            except ClientDisconnect:  # whoever asked left before the end: nobody to answer
                pass
            except Exception as error:  # allow-broad: every failure is counted and answered
                away = faults.is_database_away(error)
                faults.report(faults.Fault.DATABASE_AWAY if away else faults.Fault.REQUEST, error)
                meter.failed = True
                if status is not None:
                    raise AnswerCutShort from None
                notice = notices.UNAVAILABLE if away else notices.FAILED
                await notices.answer(notice, scope)(scope, receive, send_with_rid)
            finally:
                meter.failed = meter.failed or (status or 0) >= 500
                if scope.get("path") not in _OWN_CHECKS and (meter.failed or not listening):
                    timings.record(meter)
                self._say(scope, meter, status)
                request_id_var.reset(token)

    @staticmethod
    def _say(scope, meter: metering.Meter, status: int | None) -> None:
        route, ms = meter.route(), meter.ms()
        logger.log(
            logging.DEBUG if scope.get("path") in _OWN_CHECKS else logging.INFO,
            "%s -> %s (%dms, %d queries)", route, status, ms, meter.queries,
            extra={"route": route, "status": status, "ms": ms, "queries": meter.queries,
                   "user_id": scope.get("mayinsa_user_id")},
        )
