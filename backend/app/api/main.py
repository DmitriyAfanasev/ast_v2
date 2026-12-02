"""Создание HTTP-приложения и подключение маршрутов."""

import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.routers import auth, health, mail, platforms, quotes
from app.auth.service import AuthStore
from app.infra.files import LocalFiles
from app.infra.postgres import PostgresQuotes
from app.infra.runtime import pool


class HealthAccessFilter(logging.Filter):
    """Исключает проверки готовности из access-лога Uvicorn, сохраняя остальные записи."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str):
            return args[2].partition("?")[0] != "/health"
        return True


logging.getLogger("uvicorn.access").addFilter(HealthAccessFilter())


@asynccontextmanager
async def lifespan(app: FastAPI):
    db = await pool()
    app.state.repo = PostgresQuotes(db)
    await app.state.repo.migrate()
    app.state.auth = AuthStore(db)
    app.state.files = LocalFiles(os.getenv("QUOTE_FILES_PATH", "/data/quotes"))
    yield
    await db.close()


app = FastAPI(title="AST Leasing API", version="1.0", lifespan=lifespan)
app.include_router(auth.router)
app.include_router(mail.router)
app.include_router(quotes.router)
app.include_router(platforms.router)
app.include_router(health.router)
