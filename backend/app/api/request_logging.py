"""Пишет итог запроса с шаблоном маршрута и идентификатором, созданным сервером."""

import logging
from dataclasses import dataclass
from time import perf_counter
from uuid import uuid4

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.logging import log_context

log = logging.getLogger(__name__)


@dataclass
class _ResponseState:
    """Хранит статус ответа, записанный ASGI-сообщением.

    :ivar status: Код ответа HTTP.
    """

    status: int = 500


class RequestLoggingMiddleware:
    """Добавляет идентификатор запроса и пишет итог обращения.

    :ivar app: Экземпляр приложения.
    """

    def __init__(self, app: ASGIApp) -> None:
        """Запоминает следующее ASGI-приложение.

        :param app: Экземпляр приложения.
        """
        self.app = app

    async def __call__(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        """Обрабатывает запрос и записывает результат после ответа.

        :param scope: Область действия операции.
        :param receive: Получение события ASGI.
        :param send: Отправка события ASGI.
        """
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = uuid4().hex
        started = perf_counter()
        response_state = _ResponseState()

        async def send_with_request_id(message: Message) -> None:
            """Добавляет идентификатор запроса к заголовкам ответа и запоминает статус.

            :param message: Письмо или его MIME-часть.
            """
            if message["type"] == "http.response.start":
                response_state.status = message["status"]
                MutableHeaders(scope=message)["x-request-id"] = request_id
            await send(message)

        with log_context(request_id=request_id):
            try:
                await self.app(scope, receive, send_with_request_id)
            except Exception:
                log.exception("HTTP request failed")
                raise
            finally:
                if scope["path"] != "/health" or response_state.status >= 400:
                    log.log(
                        logging.ERROR if response_state.status >= 500 else logging.INFO,
                        "HTTP request completed",
                        extra={
                            "event_fields": {
                                "method": scope["method"],
                                "route": getattr(scope.get("route"), "path", None),
                                "status": response_state.status,
                                "duration_ms": round((perf_counter() - started) * 1000, 1),
                            }
                        },
                    )
