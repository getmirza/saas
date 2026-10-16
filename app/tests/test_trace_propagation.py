"""
saas: real-app trace ingress/echo and the trace field in the text log format.
Shared adapter behaviour lives in ``test_tracing.py``.
"""

import logging
import re

from fastapi.testclient import TestClient

from server.config import Settings
from server.server import app as fastapi_app
from utils.tracing import trace_scope

UUID7 = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
INBOUND = "0192f3a4-5b6c-7d8e-9f01-23456789eeee"


def test_real_app_mints_echoes_and_replaces() -> None:
    client = TestClient(fastapi_app)
    assert UUID7.match(client.get("/health").headers["X-Trace-ID"])
    assert client.get("/health", headers={"X-Trace-ID": INBOUND}).headers["X-Trace-ID"] == INBOUND
    assert UUID7.match(client.get("/health", headers={"X-Trace-ID": "a" * 300}).headers["X-Trace-ID"])


def test_error_responses_carry_the_trace_id() -> None:
    response = TestClient(fastapi_app).get("/no-such-route", headers={"X-Trace-ID": INBOUND})
    assert response.status_code == 404
    assert response.headers["X-Trace-ID"] == INBOUND


def test_text_log_format_prints_the_trace_id() -> None:
    config = Settings.get_log_config()["formatters"]["standard"]
    formatter = logging.Formatter(config["format"], style=config["style"], defaults=config["defaults"])
    make = logging.getLogger("trace-test").makeRecord
    with trace_scope(INBOUND):
        inside = formatter.format(make("t", logging.INFO, "f", 1, "hello", (), None, func="fn"))
    outside = formatter.format(make("t", logging.INFO, "f", 1, "hello", (), None, func="fn"))
    assert f"[trace={INBOUND}] hello" in inside
    assert "[trace=-] hello" in outside
