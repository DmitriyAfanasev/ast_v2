"""Команды личного чата и подтверждение владения каналами."""

from dataclasses import dataclass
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


class Accounts(Protocol):
    """Задаёт атомарные операции регистрации и привязки."""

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
