"""Log request outcomes with route templates and a server-generated identifier."""

import logging
from time import perf_counter
from uuid import uuid4

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.logging import log_context

log = logging.getLogger(__name__)


class RequestLoggingMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = uuid4().hex
        started = perf_counter()
        status = 500

        async def send_with_request_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message)["x-request-id"] = request_id
            await send(message)

        with log_context(request_id=request_id):
            try:
                await self.app(scope, receive, send_with_request_id)
            except Exception:
                log.exception("HTTP request failed")
                raise
            finally:
                if scope["path"] != "/health" or status >= 400:
                    log.log(
                        logging.ERROR if status >= 500 else logging.INFO,
                        "HTTP request completed",
                        extra={
                            "event_fields": {
                                "method": scope["method"],
                                "route": getattr(scope.get("route"), "path", None),
                                "status": status,
                                "duration_ms": round((perf_counter() - started) * 1000, 1),
                            }
                        },
                    )
