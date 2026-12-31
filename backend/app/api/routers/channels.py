"""Принимает только подписанные секретом события личных чатов."""

import asyncio
import secrets
from datetime import datetime
from typing import Annotated, Literal

from dishka.integrations.fastapi import DishkaRoute, FromDishka
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from app.accounts.cabinet import Cabinet, Dialog
from app.accounts.channels import AccessHistory, Action, Method
from app.accounts.models import SessionUser
from app.api.dependencies import current_user, same_origin
from app.api.routers.auth import _set_session_cookie
from app.api.schemas.auth import VerificationResponse
from app.core.security import COOKIE_NAME
from app.infra.bot_delivery import BotDelivery, DeliveryFailed
from app.infra.bot_updates import Update
from app.infra.channels import ChannelStore

router = APIRouter(prefix="/api/auth", route_class=DishkaRoute)


class BotNames(BaseModel):
    """Публичные имена настроенных ботов без секретов и адресов API."""

    telegram: str | None
    max: str | None


@router.get("/bots")
async def bots(delivery: FromDishka[BotDelivery]) -> BotNames:
    """Возвращает только ссылки на включённые каналы входа."""
    settings = delivery.settings
    telegram = settings.channel_telegram_name if delivery.credentials("telegram")[1] else None
    maximum = settings.channel_max_name if delivery.credentials("max")[1] else None
    return BotNames(telegram=telegram or None, max=maximum or None)


class EventResponse(BaseModel):
    """Описывает одно успешное действие в кабинете."""

    action: Action
    method: Method
    created_at: datetime


class AccountAccess(BaseModel):
    """Показывает подтверждённые способы связи и историю доступа."""

    methods: list[str]
    events: list[EventResponse]


@router.get("/access")
async def access(
    user: Annotated[SessionUser, Depends(current_user)],
    history: FromDishka[AccessHistory],
    state: FromDishka[Dialog],
) -> AccountAccess:
    """Возвращает историю только для владельца текущей сессии."""
    connections = await state.connections(user["id"])
    methods = sorted(connections.providers)
    if connections.email:
        methods.insert(0, "email")
    events = await history.recent(user["id"])
    return AccountAccess(
        methods=methods,
        events=[EventResponse.model_validate(e, from_attributes=True) for e in events],
    )


class LoginCode(BaseModel):
    """Передаёт одноразовое разрешение в теле запроса."""

    code: str = Field(min_length=24, max_length=24)


@router.post("/bot-login", dependencies=[Depends(same_origin)])
async def login(
    body: LoginCode,
    request: Request,
    response: Response,
    accounts: FromDishka[ChannelStore],
) -> VerificationResponse:
    """Обменивает код из личного чата на сессию браузера."""
    session = await accounts.login(body.code, request.cookies.get(COOKIE_NAME))
    if not session:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Недействительный или истёкший код")
    _set_session_cookie(response, session)
    return VerificationResponse(ok=True)


@router.post("/bots/{provider}", status_code=status.HTTP_204_NO_CONTENT)
async def webhook(
    provider: Literal["telegram", "max"],
    request: Request,
    body: Update,
    accounts: FromDishka[ChannelStore],
    cabinet: FromDishka[Cabinet],
    delivery: FromDishka[BotDelivery],
) -> None:
    """Проверяет секрет до обработки и подавляет дубли обновлений."""
    header, secret = delivery.credentials(provider)
    supplied = request.headers.get(header, "")
    if not secret or not secrets.compare_digest(secret.encode(), supplied.encode()):
        raise HTTPException(status.HTTP_403_FORBIDDEN)
    parsed = body.parse(provider)
    if not parsed:
        return
    chat, event, message = parsed
    if not delivery.allowed(chat) or not await accounts.accept(provider, event):
        return
    if event.startswith("cb:"):
        await asyncio.to_thread(delivery.ack, chat, event[3:])
    reply = await cabinet.respond(chat, message)
    try:
        await asyncio.to_thread(delivery.send, chat, reply)
    except DeliveryFailed:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY) from None
