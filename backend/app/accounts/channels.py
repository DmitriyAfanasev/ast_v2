"""Команды личного чата и подтверждение владения каналами."""

from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import UUID

from app.domain.errors import InvalidListing
from app.quotes.links import resolve_link
from app.quotes.quota import QuoteQuotaExceeded
from app.quotes.user_ports import UserQuotes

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
    "Есть аккаунт? Отправьте /email адрес@почты или получите /link в другом боте "
    "и пришлите сюда /confirm код.\nДля нового аккаунта без почты отправьте /register."
)
MENU = (
    "Отправьте ссылку на автомобиль для создания КП.\n/history — последние КП\n"
    "/login — код входа на сайт\n/link — подключить другой бот\n/email адрес — добавить почту\n"
    "/merge адрес — запросить перенос КП из дубля в почтовый аккаунт"
)


async def answer(
    chat: Chat,
    message: str,
    accounts: Accounts,
    quotes: UserQuotes,
) -> str:
    """Выполняет явную команду и сохраняет КП в общей истории владельца."""
    command, _, value = message.strip().partition(" ")
    member = await accounts.member(chat)
    if command == "/confirm":
        if await accounts.confirm(chat, value.strip()):
            return "Канал подключён.\n" + MENU
        return "Код недействителен или канал уже занят. Аккаунты не объединены."
    if member is None:
        if command == "/register":
            if await accounts.register(chat):
                return "Аккаунт создан.\n" + MENU
            return "Канал уже зарегистрирован. Если доступ закрыт, обратитесь в поддержку."
        return WELCOME
    if command in ("/login", "/link"):
        code = await accounts.issue(chat, command[1:])
        if not code:
            return "Доступ закрыт."
        target = (
            "на странице входа AST" if command == "/login" else "в другом боте AST после /confirm"
        )
        return f"Введите код {target} в течение 5 минут. Никому его не передавайте.\n{code}"
    if command == "/history":
        history = await quotes.list_for_user(member.id, 5)
        return "\n".join(f"{q.id} — {q.status.value}" for q in history) or "Заявок пока нет."
    if message.startswith(("https://", "http://")):
        try:
            platform, url = resolve_link(message.strip())
            quote = await quotes.create(
                url,
                platform,
                member.id,
                enforce_daily_limit=not member.admin,
            )
        except InvalidListing:
            return "Проверьте ссылку на объявление."
        except QuoteQuotaExceeded:
            return "Дневной лимит КП исчерпан."
        return f"КП {quote.id} в очереди. Статус — /history, PDF — в личном кабинете."
    return MENU
