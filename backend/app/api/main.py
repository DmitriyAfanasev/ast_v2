"""Создание HTTP-приложения и подключение маршрутов."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from dishka import make_async_container
from dishka.integrations.fastapi import setup_dishka
from fastapi import FastAPI
from pydantic.json_schema import JsonSchemaValue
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
from app.core.schema_docs import keep_public_description
from app.infra.auth import expire_login_attempts
from app.infra.bot_results import send_results
from app.infra.container import ApplicationProvider


class HealthAccessFilter(logging.Filter):
    """Исключает проверки готовности из access-лога Uvicorn, сохраняя остальные записи."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Пропускает запись, если это не успешная проверка готовности.

        :param record: Запись журнала доступа.
        :returns: True, если запись следует оставить в журнале.
        """
        args = record.args
        if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str):
            return args[2].partition("?")[0] != "/health"
        return True


logging.getLogger("uvicorn.access").addFilter(HealthAccessFilter())


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Проверяет подключение к БД при старте и закрывает контейнер при остановке.

    :param app: Экземпляр приложения.
    :yields: Управление на время действия контекста.
    """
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


class LeasingAPI(FastAPI):
    """Публикует описания контрактов без внутренней документации Python."""

    def openapi(self) -> JsonSchemaValue:
        """Сохраняет исходные описания моделей при построении OpenAPI.

        :returns: Кэшируемая схема API с публичными описаниями.
        """
        if self.openapi_schema is None:
            schema = super().openapi()
            for model in schema.get("components", {}).get("schemas", {}).values():
                keep_public_description(model)
            return schema
        return self.openapi_schema


app = LeasingAPI(title="AST Leasing API", version="1.0", lifespan=lifespan)
app.include_router(auth.router)
app.include_router(channels.router)
app.include_router(users.router)
app.include_router(mail.router)
app.include_router(seller_exclusions.router)
app.include_router(quotes.router)
app.include_router(platforms.router)
app.include_router(health.router)

setup_dishka(make_async_container(ApplicationProvider()), app)
