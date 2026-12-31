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
from time import monotonic
from types import TracebackType
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

type LogValue = str | int | float
_context: ContextVar[dict[str, LogValue] | None] = ContextVar("log_context", default=None)
_url = re.compile(r"\b[a-zA-Z][a-zA-Z0-9+.-]*://[^\s'\"><]+")
_email = re.compile(r"[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}")


class LoggingSettings(BaseSettings):
    """Выбирает JSON для сборщика или компактный текст для просмотра человеком.

    :cvar model_config: Параметры проверки и сериализации модели.
    :ivar log_format: Формат записей журнала.
    """

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    log_format: Literal["json", "text"] = "json"


class LibraryNoiseFilter(logging.Filter):
    """Пропускает события приложения и предупреждения сторонних библиотек."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Убирает сторонний INFO/DEBUG до форматирования и записи в контейнер.

        :param record: Запись журнала доступа.
        :returns: True, если запись следует оставить в журнале.
        """
        return record.name.startswith(("app.", "uvicorn")) or record.levelno >= logging.WARNING


@contextmanager
def measure_stage(logger: logging.Logger, stage: str) -> Iterator[None]:
    """Записывает длительность этапа при любом исходе, включая отмену.

    :param logger: Журнал выполняющего этап модуля.
    :param stage: Постоянное имя этапа без данных заявки.
    :yields: Управление измеряемой операции.
    """
    started = monotonic()
    completed = False
    try:
        yield
        completed = True
    finally:
        fields = {
            "event": "offer_stage_duration",
            "stage": stage,
            "duration_ms": round((monotonic() - started) * 1000),
            "completed": completed,
        }
        logger.info("Замер времени этапа %s", stage, extra={"event_fields": fields})


@contextmanager
def log_context(**fields: LogValue) -> Iterator[None]:
    """Добавляет идентификаторы операции в структурированные записи.

    :param fields: Поля для обработки.
    :yields: Управление до выхода из контекста.
    """
    token = _context.set({**(_context.get() or {}), **fields})
    try:
        yield
    finally:
        _context.reset(token)


class JsonFormatter(logging.Formatter):
    """Форматирует записи в JSON и очищает служебные поля.

    :ivar service: Прикладной сервис.
    """

    def __init__(self, service: str) -> None:
        """Запоминает имя сервиса.

        :param service: Прикладной сервис.
        """
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:
        # Application messages use explicitly selected fields. Libraries can put
        # protocol payloads or credentials directly into their log messages.
        """Собирает JSON-запись и сохраняет traceback один раз.

        :param record: Запись для обработки.
        :returns: Отформатированная запись журнала.
        """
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


class TextFormatter(JsonFormatter):
    """Показывает безопасные поля JSON-записи в одной читаемой строке."""

    def format(self, record: logging.LogRecord) -> str:
        """Сохраняет маскирование адресов и безопасный traceback JSON-форматтера.

        :param record: Запись для обработки.
        :returns: Отформатированная запись журнала.
        """
        payload = json.loads(super().format(record))
        payload.pop("timestamp")
        timestamp = datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds")
        timestamp = timestamp.replace("+00:00", "Z")
        level = payload.pop("level").upper()
        service = payload.pop("service")
        logger = payload.pop("logger")
        message = payload.pop("message").replace("\r", "\\r").replace("\n", "\\n")
        frames = payload.pop("traceback", [])
        context = " ".join(
            f"{key}={json.dumps(value, ensure_ascii=False)}" for key, value in payload.items()
        )
        prefix = f"{timestamp} {level:<7} {service} {logger}"
        if context:
            prefix += f" {context}"
        line = f"{prefix} | {message}"
        if frames:
            trace = " > ".join(
                f"{frame['file']}:{frame['line']}({frame['function']})" for frame in frames
            )
            line += f" | traceback={json.dumps(trace, ensure_ascii=False)}"
        return line


def configure_logging(service: str) -> None:
    """Настраивает единый формат логов и обработчик неожиданных сбоев.

    :param service: Прикладной сервис.
    """
    handler = logging.StreamHandler(sys.stdout)
    formatter = TextFormatter if LoggingSettings().log_format == "text" else JsonFormatter
    handler.setFormatter(formatter(service))
    handler.addFilter(LibraryNoiseFilter())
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
        """Записывает необработанное исключение с контекстом.

        :param exception_type: Класс возникшего исключения.
        :param exception: Ошибка при выполнении операции.
        :param tb: Стек вызовов при ошибке.
        """
        if issubclass(exception_type, KeyboardInterrupt):
            sys.__excepthook__(exception_type, exception, tb)
            return
        logging.getLogger("app.runtime").critical(
            "Unhandled process error", exc_info=(exception_type, exception, tb)
        )

    sys.excepthook = log_uncaught
