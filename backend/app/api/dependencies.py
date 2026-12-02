"""Общие зависимости и проверки HTTP-запросов."""

from typing import Annotated
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import Depends, HTTPException, Request, status

from app.api.injection import get_auth, get_repo
from app.core.security import COOKIE_NAME
from app.domain.permissions import MAIL_HISTORY_READ
from app.infra.auth import AuthStore
from app.infra.postgres import PostgresQuotes


async def same_origin(request: Request):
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


async def current_user(request: Request, auth: Annotated[AuthStore, Depends(get_auth)]):
    session = request.cookies.get(COOKIE_NAME)
    user = await auth.get_user(session) if session else None
    if not user:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Требуется вход")
    return user


def require_permission(permission: str):
    async def dependency(user: Annotated[dict, Depends(current_user)]):
        if permission not in user.get("permissions", ()):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Недостаточно прав")
        return user

    return dependency


require_mail_history = require_permission(MAIL_HISTORY_READ)


async def require_quote_owner(
    quote_id: UUID,
    user: Annotated[dict, Depends(current_user)],
    repo: Annotated[PostgresQuotes, Depends(get_repo)],
):
    if not await repo.owned_by(quote_id, user["id"]):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Заявка не найдена")
