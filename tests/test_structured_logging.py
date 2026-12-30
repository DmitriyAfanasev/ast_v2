import json
import logging
from io import StringIO

import httpx
from app.api.request_logging import RequestLoggingMiddleware
from app.core.logging import JsonFormatter, LibraryNoiseFilter, TextFormatter, log_context
from fastapi import FastAPI


def test_library_noise_filter_keeps_application_events_and_external_warnings() -> None:
    """Скрывает бесполезные INFO библиотеки, сохраняя события приложения и отказы."""
    stream = StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter("mail-search"))
    handler.addFilter(LibraryNoiseFilter())
    for name, level, message in (
        ("httpx", logging.INFO, "request-secret"),
        ("app.test", logging.INFO, "Поиск начат"),
        ("httpx", logging.WARNING, "warning-secret"),
    ):
        handler.handle(logging.LogRecord(name, level, __file__, 1, message, (), None))
    records = list(map(json.loads, stream.getvalue().splitlines()))
    assert len(records) == 2
    assert records[0]["message"] == "Поиск начат"
    assert records[1]["logger"] == "httpx"
    assert records[1]["level"] == "warning"
    assert "secret" not in stream.getvalue()


def test_text_format_keeps_context_and_safe_exception_on_one_line(caplog) -> None:
    """Показывает UID и причину сбоя без URL, секретов и поддельных строк лога."""
    with caplog.at_level(logging.ERROR), log_context(mail_uid=347):
        try:
            raise RuntimeError("exception-secret")
        except RuntimeError:
            logging.getLogger("app.test").exception(
                "Проверка\nкарточки https://name:password@example.org/?token=query-secret"
            )
        line = TextFormatter("mail-search").format(caplog.records[-1])
    assert len(line.splitlines()) == 1
    assert "ERROR" in line
    assert "mail_uid=347" in line
    assert "Проверка\\nкарточки [url]" in line
    assert line.index("Проверка") < line.index("traceback=")
    assert 'exception="RuntimeError"' in line
    assert "test_structured_logging.py" in line
    assert "secret" not in line
    assert "password" not in line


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
