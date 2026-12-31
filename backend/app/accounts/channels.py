"""Команды личного чата и подтверждение владения каналами."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol
from uuid import UUID

Provider = Literal["telegram", "max"]


@dataclass(frozen=True)
class Chat:
    """Определяет отправителя по данным проверенного события бота."""

    provider: Provider
    subject: int


@dataclass(frozen=True)
class Member:
    """Содержит владельца заявок и право обхода дневного лимита."""

    id: UUID
    admin: bool


Method = Literal["email", "telegram", "max"]
Action = Literal["register", "login", "link", "merge"]


@dataclass(frozen=True)
class AccessEvent:
    """Показывает способ доступа без кодов и идентификаторов чатов."""

    action: Action
    method: Method
    created_at: datetime


class AccessHistory(Protocol):
    """Читает историю текущего пользователя."""

    async def recent(self, uid: UUID) -> list[AccessEvent]:
        """Возвращает последние события от новых к старым."""


class Accounts(Protocol):
    """Задаёт атомарные операции регистрации и привязки."""

    async def email(
        self,
        chat: Chat,
        address: str,
        *,
        merge: bool = False,
    ) -> str | None:
        """Выпускает разрешение только при допустимой привязке адреса."""

    async def merge(self, chat: Chat, token: str) -> bool:
        """Переносит данные дубля после подтверждения владельцем почты."""

    async def member(self, chat: Chat) -> Member | None:
        """Возвращает только активного владельца."""

    async def register(self, chat: Chat) -> bool:
        """Создаёт пользователя только для свободного канала."""

    async def issue(self, chat: Chat, purpose: str) -> str | None:
        """Выпускает разрешение активного пользователя."""

    async def confirm(self, chat: Chat, code: str) -> bool:
        """Проверяет разрешение и сохраняет привязку без перезаписи."""


WELCOME = (
    "Добро пожаловать в AST Leasing!\nЕсли у вас уже есть аккаунт, войдите по почте "
    "или получите код в настройках другого бота. Для регистрации почта не нужна."
)
