import json
import logging
from io import StringIO

import httpx
from app.api.request_logging import RequestLoggingMiddleware
from app.core.logging import JsonFormatter, log_context
from fastapi import FastAPI


def test_exception_log_contains_frames_without_secret_data(caplog):
    logger = logging.getLogger("app.test")
    with caplog.at_level(logging.ERROR), log_context(quote_id="quote-1", attempt=2):
        try:
            raise RuntimeError("exception-secret")
        except RuntimeError:
            logger.exception(
                "Provider failed for %s", "https://name:password@example.org/?token=query-secret"
            )

        line = JsonFormatter("quote_worker").format(caplog.records[-1])
    record = json.loads(line)
    assert record["quote_id"] == "quote-1"
    assert record["attempt"] == 2
    assert record["exception"] == "RuntimeError"
    assert record["traceback"][-1]["file"] == "test_structured_logging.py"
    assert "password" not in line
    assert "query-secret" not in line
    assert "exception-secret" not in line


async def test_request_logs_template_and_returns_generated_id():
    app = FastAPI()

    @app.get("/examples/{value}")
    async def example(value: str):
        return {"value": value}

    @app.get("/failure")
    async def failure():
        raise ValueError("exception-secret")

    stream = StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter("api"))
    logger = logging.getLogger("app.api.request_logging")
    previous_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        transport = httpx.ASGITransport(
            app=RequestLoggingMiddleware(app), raise_app_exceptions=False
        )
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get(
                "/examples/private-path?token=query-secret",
                headers={"Authorization": "Bearer token-secret", "X-Request-ID": "client-id"},
            )
            failure_response = await client.get("/failure")
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)

    output = stream.getvalue()
    success, error, failed_request = map(json.loads, output.splitlines())
    assert success["route"] == "/examples/{value}"
    assert success["status"] == 200
    assert success["request_id"] == response.headers["X-Request-ID"]
    assert len(success["request_id"]) == 32
    assert error["exception"] == "ValueError"
    assert (
        error["request_id"]
        == failed_request["request_id"]
        == failure_response.headers["X-Request-ID"]
    )
    assert failed_request["status"] == 500
    assert "private-path" not in output
    assert "query-secret" not in output
    assert "token-secret" not in output
    assert "exception-secret" not in output
