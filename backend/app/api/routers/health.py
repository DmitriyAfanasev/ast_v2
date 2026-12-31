"""Проверка готовности сервиса."""

from dishka.integrations.fastapi import DishkaRoute, FromDishka
from fastapi import APIRouter
from sqlalchemy import literal, select
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(tags=["health"], route_class=DishkaRoute)


@router.get("/health")
async def health(session: FromDishka[AsyncSession]) -> dict[str, str]:
    """Проверяет доступность базы данных и возвращает статус готовности.\f

    :param session: Сессия базы данных текущего запроса.
    :returns: Состояние сервиса.
    """
    await session.execute(select(literal(1)))
    return {"status": "ok"}
