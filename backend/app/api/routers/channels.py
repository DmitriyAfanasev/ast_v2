"""Принимает только подписанные секретом события личных чатов."""

import asyncio
import secrets
from typing import Literal

from dishka.integrations.fastapi import DishkaRoute, FromDishka
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field, ValidationError

from app.accounts.bot_views import CANCEL, Screen, Step
from app.accounts.cabinet import Cabinet
from app.accounts.channels import Chat
from app.accounts.errors import VerificationUnavailable
from app.api.dependencies import same_origin
from app.api.routers.auth import _set_session_cookie
from app.api.schemas.auth import VerificationAddress, VerificationResponse
from app.core.security import COOKIE_NAME
from app.infra.bot_delivery import BotDelivery, DeliveryFailed
from app.infra.bot_state import BotState
from app.infra.bot_updates import Update
from app.infra.channels import ChannelStore
from app.infra.verification_mail import SmtpVerificationMail

router = APIRouter(prefix="/api/auth", route_class=DishkaRoute)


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


async def send_code(
    chat: Chat,
    message: str,
    accounts: ChannelStore,
    mail: SmtpVerificationMail,
    state: BotState,
) -> Screen:
    """Отправляет код, не раскрывая наличие адреса в системе."""
    try:
        command, _, value = message.partition(" ")
        merge = command == "/merge"
        address = VerificationAddress(email=value.strip()).email
    except ValidationError:
        return Screen("Проверьте адрес электронной почты и повторите подключение.")
    try:
        mail.ensure_available()
        if token := await accounts.email(chat, address, merge=merge):
            await mail.send_channel_code(address, chat.provider, token, merge=merge)
    except VerificationUnavailable:
        return Screen("Почта временно недоступна.")
    member = await accounts.member(chat)
    await state.wait(
        chat,
        member.id if member else None,
        Step("/merge_confirm" if merge else "/confirm"),
    )
    return Screen(
        "Если адрес доступен, на него придёт письмо. Вставьте код или команду "
        "из письма в этот чат в течение 5 минут.",
        CANCEL,
    )


@router.post("/bots/{provider}", status_code=status.HTTP_204_NO_CONTENT)
async def webhook(
    provider: Literal["telegram", "max"],
    request: Request,
    body: Update,
    accounts: FromDishka[ChannelStore],
    mail: FromDishka[SmtpVerificationMail],
    cabinet: FromDishka[Cabinet],
    state: FromDishka[BotState],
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
    message = message.strip()
    if not message.startswith("/"):
        member = await accounts.member(chat)
        command = await state.email_input(chat, member.id if member else None)
        if command:
            message = f"{command} {message}"
    if message.startswith("/merge_confirm "):
        if await accounts.merge(chat, message.partition(" ")[2].strip()):
            reply = Screen("Чат и история КП перенесены в почтовый аккаунт.")
        else:
            reply = Screen("Перенос невозможен. Проверьте код и привязки.")
    elif message.startswith(("/email ", "/merge ")):
        reply = await send_code(chat, message, accounts, mail, state)
    else:
        reply = await cabinet.respond(chat, message)
    try:
        await asyncio.to_thread(delivery.send, chat, reply)
    except DeliveryFailed:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY) from None
