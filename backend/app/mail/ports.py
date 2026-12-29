"""Интерфейсы чтения и управления обработкой почтовых заявок."""

from datetime import date, datetime
from enum import Enum, auto
from typing import Protocol
from uuid import UUID

from app.domain.followups import FollowupCandidate, FollowupIssue, FollowupThread
from app.mail.models import (
    FollowupFilter,
    MailDecision,
    MailHistoryPage,
    MailHistoryStatus,
    MailRetryResult,
)
from app.mail.review import ListingPick
from app.services.offer_progress import OfferComparison


class SubmissionFailure(Enum):
    """Отличает безопасный для повтора отказ от неизвестного результата передачи."""

    NOT_SUBMITTED = auto()
    UNKNOWN = auto()


class PreparedFollowup(Protocol):
    """Подготовленное письмо с неизменным идентификатором для резервирования."""

    @property
    def message_id(self) -> str:
        """Возвращает идентификатор до обращения к почтовому серверу."""
        ...

    async def submit(self) -> bytes | SubmissionFailure:
        """Передаёт письмо один раз и возвращает копию для архива или вид сбоя."""
        ...


class FollowupMailbox(Protocol):
    """Сверяет почтовую ветку и готовит ответ без вложений и копий."""

    async def prepare(
        self,
        item: FollowupCandidate,
        text: str,
    ) -> PreparedFollowup | FollowupIssue:
        """Проверяет заявку, получателя и отсутствие ответа без отправки письма."""
        ...


class FollowupRepository(Protocol):
    """Хранит состояние напоминания и списка звонков между запусками воркера."""

    async def prepare_calls(self, now: datetime) -> None:
        """После сверки входящих разрешает публикацию заявок без ответа."""
        ...

    async def candidates(self, now: datetime) -> list[FollowupCandidate]:
        """Возвращает готовые к сверке заявки в порядке отправки КП."""
        ...

    async def record_issue(
        self,
        item: FollowupCandidate,
        issue: FollowupIssue,
        now: datetime,
    ) -> None:
        """Фиксирует причину пропуска, если заявка всё ещё актуальна."""
        ...

    async def reserve(
        self,
        item: FollowupCandidate,
        message_id: str,
        now: datetime,
    ) -> bool:
        """Разрешает одну попытку SMTP после повторной проверки и фиксации Message-ID."""
        ...

    async def release(self, thread: FollowupThread, message_id: str) -> None:
        """Возвращает касание в очередь только при гарантированном отказе до передачи."""
        ...

    async def confirm(
        self,
        thread: FollowupThread,
        message_id: str,
        sent_at: datetime,
        raw: bytes,
    ) -> None:
        """Фиксирует время касания и ставит копию в очередь архивации атомарно."""
        ...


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
        followup: FollowupFilter | None = None,
    ) -> MailHistoryPage:
        """Возвращает страницу с учётом дат и статуса."""
        ...

    async def comparison(self, message_id: str) -> OfferComparison | None:
        """Возвращает сохранённый отбор по заявке из текущего ящика."""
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
