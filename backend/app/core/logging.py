"""Structured container logs and correlation for application operations."""

import json
import logging
import re
import sys
import traceback
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType

type LogValue = str | int | float
_context: ContextVar[dict[str, LogValue] | None] = ContextVar("log_context", default=None)
_url = re.compile(r"\b[a-zA-Z][a-zA-Z0-9+.-]*://[^\s'\"><]+")
_email = re.compile(r"[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}")


@contextmanager
def log_context(**fields: LogValue) -> Iterator[None]:
    """Добавляет идентификаторы операции в структурированные записи."""
    token = _context.set({**(_context.get() or {}), **fields})
    try:
        yield
    finally:
        _context.reset(token)


class JsonFormatter(logging.Formatter):
    """Форматирует записи в JSON и очищает служебные поля."""

    def __init__(self, service: str) -> None:
        """Запоминает имя сервиса."""
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:
        # Application messages use explicitly selected fields. Libraries can put
        # protocol payloads or credentials directly into their log messages.
        """Собирает JSON-запись и сохраняет traceback один раз."""
        if record.name.startswith(("app.", "uvicorn")):
            message = _email.sub("[email]", _url.sub("[url]", record.getMessage()))
        else:
            message = "External library log"
        payload = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname.lower(),
            "service": self.service,
            "logger": record.name,
            "message": message,
            **(_context.get() or {}),
            **getattr(record, "event_fields", {}),
        }
        if record.exc_info and record.exc_info[0] is not None:
            exception_type, _, tb = record.exc_info
            # Exception values, source lines and locals can contain request data,
            # SQL parameters, provider responses, or credentials.
            payload["exception"] = exception_type.__name__
            payload["traceback"] = [
                {
                    "file": Path(frame.f_code.co_filename).name,
                    "line": line,
                    "function": frame.f_code.co_name,
                }
                for frame, line in traceback.walk_tb(tb)
            ]
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(service: str) -> None:
    """Настраивает единый формат логов и обработчик неожиданных сбоев."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter(service))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    logging.getLogger("fontTools").setLevel(logging.WARNING)

    # Убираем дублирующие обработчики библиотек, печатающие необработанные URL.
    for name in tuple(logging.Logger.manager.loggerDict):
        if name in {"faststream", "scrapling"} or name.startswith(("faststream.", "scrapling.")):
            logger = logging.getLogger(name)
            logger.handlers.clear()
            logger.propagate = True

    def log_uncaught(
        exception_type: type[BaseException],
        exception: BaseException,
        tb: TracebackType | None,
    ) -> None:
        """Записывает необработанное исключение с контекстом."""
        if issubclass(exception_type, KeyboardInterrupt):
            sys.__excepthook__(exception_type, exception, tb)
            return
        logging.getLogger("app.runtime").critical(
            "Unhandled process error", exc_info=(exception_type, exception, tb)
        )

    sys.excepthook = log_uncaught
