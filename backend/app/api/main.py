"""Создание HTTP-приложения и подключение маршрутов."""

import logging
from contextlib import asynccontextmanager

from dishka import make_async_container
from dishka.integrations.fastapi import setup_dishka
from fastapi import FastAPI

from app.api.routers import auth, health, mail, platforms, quotes
from app.infra.container import ApplicationProvider
from app.infra.postgres import PostgresQuotes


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
    try:
        await app.state.dishka_container.get(PostgresQuotes)
        yield
    finally:
        await app.state.dishka_container.close()


app = FastAPI(title="AST Leasing API", version="1.0", lifespan=lifespan)
app.include_router(auth.router)
app.include_router(mail.router)
app.include_router(quotes.router)
app.include_router(platforms.router)
app.include_router(health.router)

setup_dishka(make_async_container(ApplicationProvider()), app)
