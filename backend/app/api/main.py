"""Создание HTTP-приложения и подключение маршрутов."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from dishka import make_async_container
from dishka.integrations.fastapi import setup_dishka
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.api.routers import (
    auth,
    channels,
    health,
    mail,
    platforms,
    quotes,
    seller_exclusions,
    users,
)
from app.infra.auth import expire_login_attempts
from app.infra.bot_results import send_results
from app.infra.container import ApplicationProvider


class HealthAccessFilter(logging.Filter):
    """Исключает проверки готовности из access-лога Uvicorn, сохраняя остальные записи."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Пропускает запись, если это не успешная проверка готовности."""
        args = record.args
        if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str):
            return args[2].partition("?")[0] != "/health"
        return True


logging.getLogger("uvicorn.access").addFilter(HealthAccessFilter())


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Проверяет подключение к БД при старте и закрывает контейнер при остановке."""
    try:
        engine = await app.state.dishka_container.get(AsyncEngine)
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
        async with asyncio.TaskGroup() as tasks:
            results = tasks.create_task(send_results(app.state.dishka_container))
            cleanup = tasks.create_task(expire_login_attempts(engine))
            try:
                yield
            finally:
                cleanup.cancel()
                results.cancel()
    finally:
        await app.state.dishka_container.close()


app = FastAPI(title="AST Leasing API", version="1.0", lifespan=lifespan)
app.include_router(auth.router)
app.include_router(channels.router)
app.include_router(users.router)
app.include_router(mail.router)
app.include_router(seller_exclusions.router)
app.include_router(quotes.router)
app.include_router(platforms.router)
app.include_router(health.router)

setup_dishka(make_async_container(ApplicationProvider()), app)
