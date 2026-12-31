"""Административные маршруты просмотра и блокировки пользователей."""

from dataclasses import asdict
from datetime import datetime
from typing import Annotated
from uuid import UUID

from dishka.integrations.fastapi import DishkaRoute, FromDishka
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, ConfigDict

from app.accounts.management import ManagedAccounts, change_account_access
from app.accounts.models import SessionUser
from app.api.dependencies import require_admin, same_origin
from app.api.schemas.auth import ProfileResponse
from app.domain.errors import EntityNotFound, StateConflict

router = APIRouter(
    prefix="/api/admin/users",
    tags=["users"],
    route_class=DishkaRoute,
    dependencies=[Depends(require_admin)],
)


class ManagedUserResponse(BaseModel):
    """Возвращает профиль, состояние аккаунта и статистику без секретных данных.

    :cvar model_config: Параметры проверки и сериализации модели.
    :ivar id: Уникальный идентификатор записи.
    :ivar email: Адрес электронной почты.
    :ivar active: Признак активности.
    :ivar email_confirmed: Подтверждён ли адрес электронной почты.
    :ivar created_at: Момент создания записи.
    :ivar profile: Профиль пользователя для отображения.
    :ivar roles: Назначенные роли.
    :ivar quotes_total: Общее число КП.
    :ivar quotes_month: Число КП за месяц.
    """

    model_config = ConfigDict(from_attributes=True)
    id: UUID
    email: str
    active: bool
    email_confirmed: bool
    created_at: datetime
    profile: ProfileResponse
    roles: list[str]
    quotes_total: int
    quotes_month: int


class UsersResponse(BaseModel):
    """Возвращает страницу зарегистрированных пользователей.

    :ivar items: Элементы выборки.
    :ivar total: Общее число записей.
    """

    items: list[ManagedUserResponse]
    total: int


class AccessBody(BaseModel):
    """Задаёт желаемое состояние доступа пользователя.

    :cvar model_config: Параметры проверки и сериализации модели.
    :ivar active: Признак активности.
    """

    model_config = ConfigDict(extra="forbid", strict=True)
    active: bool


@router.get("")
async def list_users(
    accounts: FromDishka[ManagedAccounts],
    response: Response,
    query: Annotated[str, Query(max_length=200)] = "",
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    active: bool | None = None,
    email_confirmed: bool | None = None,
) -> UsersResponse:
    """Возвращает страницу профилей; месяц статистики определяется по времени Самары.\f

    :param accounts: Хранилище учётных записей.
    :param response: Ответ внешнего сервиса.
    :param query: Параметры запроса.
    :param offset: Смещение от начала выборки.
    :param limit: Максимальное число элементов.
    :param active: Отбор по активности или None без фильтра.
    :param email_confirmed: Отбор по подтверждению почты или None без фильтра.
    :returns: Страница пользователей.
    """
    page = await accounts.list_accounts(
        query.strip(),
        offset,
        limit,
        active=active,
        email_confirmed=email_confirmed,
    )
    response.headers["Cache-Control"] = "no-store"
    return UsersResponse(
        items=[ManagedUserResponse.model_validate(asdict(item)) for item in page.items],
        total=page.total,
    )


@router.patch("/{user_id}/access", dependencies=[Depends(same_origin)])
async def set_user_access(
    user_id: UUID,
    body: AccessBody,
    accounts: FromDishka[ManagedAccounts],
    actor: Annotated[SessionUser, Depends(require_admin)],
) -> AccessBody:
    """Блокирует или разблокирует аккаунт и переводит доменные отказы в HTTP.\f

    :param user_id: Идентификатор пользователя.
    :param body: Проверенные данные тела HTTP-запроса.
    :param accounts: Хранилище учётных записей.
    :param actor: Инициатор операции.
    :returns: Сохранённые права доступа.
    :raises HTTPException: Пользователь не найден или изменение доступа недопустимо.
    """
    try:
        await change_account_access(accounts, actor["id"], user_id, body.active)
    except EntityNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except StateConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    return body
