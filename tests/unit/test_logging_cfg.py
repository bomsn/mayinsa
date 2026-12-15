"""Structured JSON logging and X-Request-ID propagation checks."""

from __future__ import annotations

import json
import logging

from starlette.testclient import TestClient

from mayinsa import config
from mayinsa.logging_cfg import JsonFormatter, request_id_var


def test_json_formatter_emits_single_line_json_with_request_id():
    fmt = JsonFormatter()
    tok = request_id_var.set("req-abc-123")
    try:
        record = logging.LogRecord(
            name="mayinsa",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="GET %s -> %s",
            args=("/v1/projects", 200),
            exc_info=None,
        )
        record.method = "GET"
        record.path = "/v1/projects"
        record.status = 200
        record.ms = 4.5
        line = fmt.format(record)
        assert "\n" not in line
        parsed = json.loads(line)
        assert parsed["request_id"] == "req-abc-123"
        assert parsed["status"] == 200
        assert parsed["path"] == "/v1/projects"
        assert parsed["level"] == "INFO"
    finally:
        request_id_var.reset(tok)


def test_request_log_middleware_propagates_and_sanitizes_request_id(monkeypatch, caplog):
    monkeypatch.setenv("DATABASE_URL", "sqlite:///ignored-by-health.db")
    monkeypatch.setenv("DOMAIN", "localhost")
    monkeypatch.setenv("LOG_FORMAT", "json")
    config.get_settings.cache_clear()
    try:
        from mayinsa.interfaces.http_api import create_app

        with caplog.at_level(logging.DEBUG, logger="mayinsa"):
            with TestClient(create_app()) as client:
                r1 = client.get("/health", headers={"X-Request-ID": "trace-42_ok"})
                assert r1.status_code == 200
                assert r1.headers["x-request-id"] == "trace-42_ok"

                # Invalid characters in header are rejected and replaced cleanly.
                r2 = client.get("/health", headers={"X-Request-ID": "bad\nheader value!"})
                assert r2.status_code == 200
                rid2 = r2.headers["x-request-id"]
                assert rid2 and len(rid2) == 16 and rid2 != "bad\nheader value!"
    finally:
        config.get_settings.cache_clear()
