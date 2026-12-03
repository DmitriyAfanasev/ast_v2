"""Общие зависимости и проверки HTTP-запросов."""

from collections.abc import Awaitable, Callable
from typing import Annotated, Any
from urllib.parse import urlsplit
from uuid import UUID

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import Depends, HTTPException, Request, status

from app.core.security import COOKIE_NAME
from app.domain.permissions import MAIL_HISTORY_READ
from app.infra.auth import AuthStore
from app.infra.postgres import PostgresQuotes


async def same_origin(request: Request) -> None:
    """Отклоняет межсайтовые изменяющие запросы, в том числе запрос входа."""
    origin = request.headers.get("origin")
    if request.headers.get("sec-fetch-site") == "cross-site":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Недопустимый источник запроса")
    if origin:
        parsed = urlsplit(origin)
        if (
            parsed.scheme not in ("http", "https")
            or parsed.netloc.lower() != request.headers.get("host", "").lower()
        ):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Недопустимый источник запроса")


@inject
async def current_user(request: Request, auth: FromDishka[AuthStore]) -> dict[str, Any]:
    session = request.cookies.get(COOKIE_NAME)
    user = await auth.get_user(session) if session else None
    if not user:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Требуется вход")
    return user


def require_permission(permission: str) -> Callable[..., Awaitable[dict[str, Any]]]:
    async def dependency(user: Annotated[dict[str, Any], Depends(current_user)]) -> dict[str, Any]:
        if permission not in user.get("permissions", ()):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Недостаточно прав")
        return user

    return dependency


require_mail_history = require_permission(MAIL_HISTORY_READ)


@inject
async def require_quote_owner(
    quote_id: UUID,
    user: Annotated[dict[str, Any], Depends(current_user)],
    repo: FromDishka[PostgresQuotes],
) -> None:
    if not await repo.owned_by(quote_id, user["id"]):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Заявка не найдена")
