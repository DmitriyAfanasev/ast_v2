"""Container entry point for the HTTP API."""

import uvicorn

from app.api.request_logging import RequestLoggingMiddleware
from app.core.logging import configure_logging


def main() -> None:
    configure_logging("api")
    from app.api.main import app

    uvicorn.run(RequestLoggingMiddleware(app), host="0.0.0.0", port=8000, log_config=None, access_log=False)


if __name__ == "__main__":
    main()
