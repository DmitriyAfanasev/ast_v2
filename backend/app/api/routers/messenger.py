"""Доступ администратора к локальным браузерам и привязка процесса Playwright."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated
from uuid import UUID

from dishka.integrations.fastapi import DishkaRoute, FromDishka
from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from pydantic import BaseModel

from app.accounts.models import SessionUser
from app.api.dependencies import require_admin, same_origin
from app.domain.errors import AccessDenied, StateConflict
from app.messenger.bridge import BrowserBridge
from app.messenger.protocol import Command, Connection, Pairing, Snapshot, Task

Bridge = BrowserBridge[Command, Snapshot]
Admin = Annotated[SessionUser, Depends(require_admin)]
AgentKey = Annotated[str, Header(alias="X-Messenger-Key")]


def private_response(response: Response) -> None:
    """Запрещает кеширование кодов и содержимого переписки."""
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(
    prefix="/api/messenger",
    tags=["messenger"],
    route_class=DishkaRoute,
    dependencies=[Depends(same_origin), Depends(private_response)],
)


class Presence(BaseModel):
    """Сообщает о подключении только текущего администратора."""

    connected: bool


@contextmanager
def translate_errors() -> Iterator[None]:
    """Преобразует отказ привязки и конфликт операций в HTTP-ошибки."""
    try:
        yield
    except AccessDenied as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    except StateConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc


@router.get("")
async def presence(user: Admin, bridge: FromDishka[Bridge]) -> Presence:
    """Возвращает состояние связи с рабочим местом."""
    return Presence(connected=bridge.connected(user["id"]))


@router.post("/pair")
async def pair(user: Admin, bridge: FromDishka[Bridge]) -> Pairing:
    """Создаёт временный код для ввода в локальном терминале."""
    with translate_errors():
        return Pairing(code=bridge.issue(user["id"]))


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
async def disconnect(user: Admin, bridge: FromDishka[Bridge]) -> None:
    """Отзывает ключ рабочего места и неиспользованный код."""
    bridge.disconnect(user["id"])


@router.post("/command")
async def execute(user: Admin, body: Command, bridge: FromDishka[Bridge]) -> Snapshot:
    """Передаёт команду браузеру текущего администратора без автоматических повторов."""
    with translate_errors():
        return await bridge.execute(user["id"], body)


@router.post("/agent/claim")
async def claim(body: Pairing, bridge: FromDishka[Bridge]) -> Connection:
    """Обменивает одноразовый код на ключ, не дающий доступа к кабинету."""
    with translate_errors():
        owner, token = bridge.claim(body.code)
        return Connection(owner=owner, token=token)


@router.post("/agent/next")
async def next_command(key: AgentKey, bridge: FromDishka[Bridge]) -> Task | None:
    """Выдаёт одно задание указанному браузеру или возвращает пустой ответ."""
    with translate_errors():
        job = await bridge.take(key)
        return Task(id=job.id, command=job.command) if job else None


@router.post("/agent/result/{job_id}", status_code=status.HTTP_204_NO_CONTENT)
async def receive(
    key: AgentKey,
    job_id: UUID,
    body: Snapshot,
    bridge: FromDishka[Bridge],
) -> None:
    """Возвращает снимок ожидающему оператору в рамках того же подключения."""
    with translate_errors():
        bridge.finish(key, job_id, body)
