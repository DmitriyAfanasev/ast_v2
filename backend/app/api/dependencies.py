"""Общие зависимости и проверки HTTP-запросов."""

from collections.abc import Awaitable, Callable
from typing import Annotated
from urllib.parse import urlsplit
from uuid import UUID

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import Depends, HTTPException, Request, status

from app.accounts.models import SessionUser
from app.accounts.ports import SessionAccounts
from app.core.security import COOKIE_NAME
from app.domain.permissions import MAIL_HISTORY_READ
from app.quotes.user_ports import UserQuotes


async def same_origin(request: Request) -> None:
    """Отклоняет межсайтовые изменяющие запросы, в том числе запрос входа.

    :param request: Входящий HTTP-запрос.
    :raises HTTPException: Недопустимый источник запроса.
    """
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
async def current_user(request: Request, auth: FromDishka[SessionAccounts]) -> SessionUser:
    """Возвращает пользователя по cookie или отклоняет запрос без активной сессии.

    :param request: Входящий HTTP-запрос.
    :param auth: Сервис авторизации.
    :returns: Пользователь с проверенными правами.
    :raises HTTPException: Требуется вход.
    """
    session = request.cookies.get(COOKIE_NAME)
    user = await auth.get_user(session) if session else None
    if not user:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Требуется вход")
    return user


def require_permission(permission: str) -> Callable[[SessionUser], Awaitable[SessionUser]]:
    """Создаёт проверку конкретного разрешения текущего пользователя.

    :param permission: Проверяемое разрешение.
    :returns: Проверка разрешения с возвратом пользователя.
    """

    async def dependency(user: Annotated[SessionUser, Depends(current_user)]) -> SessionUser:
        """Возвращает пользователя или отклоняет запрос без нужного разрешения.

        :param user: Пользователь, выполняющий операцию.
        :returns: Пользователь с проверенными правами.
        :raises HTTPException: Недостаточно прав.
        """
        if permission not in user["permissions"]:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Недостаточно прав")
        return user

    return dependency


require_mail_history = require_permission(MAIL_HISTORY_READ)


@inject
async def require_quote_owner(
    quote_id: UUID,
    user: Annotated[SessionUser, Depends(current_user)],
    repo: FromDishka[UserQuotes],
) -> None:
    """Отклоняет запрос, если заявка недоступна текущему пользователю.

    :param quote_id: Идентификатор заявки на КП.
    :param user: Пользователь, выполняющий операцию.
    :param repo: Доступ к заявкам пользователя.
    :raises HTTPException: Заявка не найдена.
    """
    if not await repo.owned_by(quote_id, user["id"]):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Заявка не найдена")


async def require_admin(user: Annotated[SessionUser, Depends(current_user)]) -> SessionUser:
    """Разрешает доступ только администратору и возвращает его аккаунт.

    :param user: Пользователь, выполняющий операцию.
    :returns: Пользователь с проверенными правами.
    :raises HTTPException: Недостаточно прав.
    """
    if "admin" not in user["roles"]:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Недостаточно прав")
    return user
