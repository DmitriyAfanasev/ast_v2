"""Общие зависимости и проверки HTTP-запросов."""

from typing import Annotated
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import Depends, HTTPException, Request

from app.auth.service import COOKIE_NAME
from app.core.config import get_settings


async def same_origin(request: Request):
    """Отклоняет межсайтовые изменяющие запросы, в том числе запрос входа."""
    origin = request.headers.get("origin")
    if request.headers.get("sec-fetch-site") == "cross-site":
        raise HTTPException(403, "Недопустимый источник запроса")
    if origin:
        parsed = urlsplit(origin)
        if (
            parsed.scheme not in ("http", "https")
            or parsed.netloc.lower() != request.headers.get("host", "").lower()
        ):
            raise HTTPException(403, "Недопустимый источник запроса")


async def current_user(request: Request):
    session = request.cookies.get(COOKIE_NAME)
    user = await request.app.state.auth.get_user(session) if session else None
    if not user:
        raise HTTPException(401, "Требуется вход")
    return user


async def require_admin(user: Annotated[dict, Depends(current_user)]):
    if not is_mail_admin(user):
        raise HTTPException(403, "Доступ к почтовой истории только для администраторов")
    return user


def is_mail_admin(user: dict) -> bool:
    email = str(user.get("email", "")).strip().casefold()
    admins = {item.strip().casefold() for item in get_settings().mail_admin_emails.split(",")}
    return bool(email) and email in admins


async def require_quote_owner(
    quote_id: UUID, request: Request, user: Annotated[dict, Depends(current_user)]
):
    if not await request.app.state.repo.owned_by(quote_id, user["id"]):
        raise HTTPException(404, "Заявка не найдена")
