"""Интерфейсы чтения и повторной обработки почтовых заявок."""

from datetime import date
from typing import Protocol

from app.mail.models import MailHistoryPage, MailRetryResult


class MailHistory(Protocol):
    """Читает историю и вложения заданного почтового ящика."""

    async def page(
        self,
        day: date | None,
        timezone: str,
        limit: int,
        before: str | None,
    ) -> MailHistoryPage:
        """Возвращает страницу за локальный календарный день или весь период."""
        ...

    async def attachment(
        self,
        message_id: str,
    ) -> bytes | None:
        """Возвращает PDF ответа, если вложение есть у заявки в этом ящике."""
        ...


class MailRetries(Protocol):
    """Меняет состояние почтовых заявок для повторной обработки."""

    async def retry_failed_request(
        self,
        message_id: str,
    ) -> MailRetryResult:
        """Ставит упавшую заявку в очередь, если подготовленный ответ отсутствует."""
        ...
