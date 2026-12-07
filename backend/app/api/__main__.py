"""Точка входа контейнера HTTP API."""

import uvicorn

from app.api.main import app
from app.api.request_logging import RequestLoggingMiddleware
from app.core.logging import configure_logging


def main() -> None:
    """Настраивает логирование и запускает сервер Uvicorn."""
    configure_logging("api")
    uvicorn.run(
        RequestLoggingMiddleware(app), host="0.0.0.0", port=8000, log_config=None, access_log=False
    )


if __name__ == "__main__":
    main()
