"""Интерфейсы чтения и управления обработкой почтовых заявок."""

from datetime import date
from typing import Protocol
from uuid import UUID

from app.mail.models import MailDecision, MailHistoryPage, MailHistoryStatus, MailRetryResult
from app.mail.review import ListingPick


class MailHistory(Protocol):
    """Читает историю и вложения заданного почтового ящика."""

    async def page(
        self,
        day: date | None,
        timezone: str,
        limit: int,
        before: str | None,
        day_to: date | None = None,
        status_filter: MailHistoryStatus | None = None,
    ) -> MailHistoryPage:
        """Возвращает страницу с учётом дат и статуса."""
        ...

    async def attachment(self, message_id: str) -> bytes | None:
        """Возвращает PDF ответа, если вложение есть у заявки в этом ящике."""
        ...


class MailCancellations(Protocol):
    """Снимает почтовые заявки с обработки до постановки ответа в очередь."""

    async def cancel_request(self, message_id: str) -> None:
        """Отменяет заявку идемпотентно или сообщает об отсутствии либо конфликте состояния."""
        ...


class MailDecisions(Protocol):
    """Принимает решение оператора по неопределённому или пропущенному письму."""

    async def decide(self, message_id: str, category: MailDecision) -> None:
        """Ставит заявку в очередь или сохраняет письмо без ответа."""
        ...


class MailListingChoices(Protocol):
    """Принимает выбор объявления из завершённого подбора."""

    async def preview_listings(self, message_id: str, picks: list[ListingPick]) -> None:
        """Ставит выбранные карточки в очередь подготовки черновика."""
        ...

    async def confirm_preview(self, message_id: str, preview_id: UUID) -> None:
        """Разрешает отправить подтверждённый оператором черновик."""
        ...

    async def select_listing(self, message_id: str, url: str) -> None:
        """Ставит в очередь КП только для карточки этой заявки без готового ответа."""
        ...


class MailRetries(Protocol):
    """Меняет состояние почтовых заявок для повторной обработки."""

    async def retry_failed_request(self, message_id: str) -> MailRetryResult:
        """Ставит упавшую заявку в очередь, если подготовленный ответ отсутствует."""
        ...
