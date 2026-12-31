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
from app.offers.progress import OfferComparison


class SubmissionFailure(Enum):
    """Отличает безопасный для повтора отказ от неизвестного результата передачи.

    :cvar NOT_SUBMITTED: Отправка не началась.
    :cvar UNKNOWN: Исход передачи неизвестен, перед повтором нужна сверка.
    """

    NOT_SUBMITTED = auto()
    UNKNOWN = auto()


class PreparedFollowup(Protocol):
    """Подготовленное письмо с неизменным идентификатором для резервирования."""

    @property
    def message_id(self) -> str:
        """Возвращает идентификатор до обращения к почтовому серверу.

        :returns: Заголовок Message-ID.
        """
        ...

    async def submit(self) -> bytes | SubmissionFailure:
        """Передаёт письмо один раз и возвращает копию для архива или вид сбоя.

        :returns: Отправленное письмо или причина сбоя.
        """
        ...


class FollowupMailbox(Protocol):
    """Сверяет почтовую ветку и готовит ответ без вложений и копий."""

    async def prepare(
        self,
        item: FollowupCandidate,
        text: str,
    ) -> PreparedFollowup | FollowupIssue:
        """Проверяет заявку, получателя и отсутствие ответа без отправки письма.

        :param item: Элемент текущей выборки.
        :param text: Обрабатываемый текст.
        :returns: Подготовленное письмо или причина отказа.
        """
        ...


class FollowupRepository(Protocol):
    """Хранит состояние напоминания и списка звонков между запусками воркера."""

    async def prepare_calls(self, now: datetime) -> None:
        """После сверки входящих разрешает публикацию заявок без ответа.

        :param now: Момент, относительно которого выполняется проверка.
        """
        ...

    async def candidates(self, now: datetime) -> list[FollowupCandidate]:
        """Возвращает готовые к сверке заявки в порядке отправки КП.

        :param now: Момент, относительно которого выполняется проверка.
        :returns: Кандидаты на повторное обращение.
        """
        ...

    async def record_issue(
        self,
        item: FollowupCandidate,
        issue: FollowupIssue,
        now: datetime,
    ) -> None:
        """Фиксирует причину пропуска, если заявка всё ещё актуальна.

        :param item: Элемент текущей выборки.
        :param issue: Проблема сопровождения.
        :param now: Момент, относительно которого выполняется проверка.
        """
        ...

    async def reserve(
        self,
        item: FollowupCandidate,
        message_id: str,
        now: datetime,
    ) -> bool:
        """Разрешает одну попытку SMTP после повторной проверки и фиксации Message-ID.

        :param item: Элемент текущей выборки.
        :param message_id: Идентификатор сообщения.
        :param now: Момент, относительно которого выполняется проверка.
        :returns: True, если операция зарезервирована.
        """
        ...

    async def release(self, thread: FollowupThread, message_id: str) -> None:
        """Возвращает касание в очередь только при гарантированном отказе до передачи.

        :param thread: Цепочка писем для повторного обращения.
        :param message_id: Идентификатор сообщения.
        """
        ...

    async def confirm(
        self,
        thread: FollowupThread,
        message_id: str,
        sent_at: datetime,
        raw: bytes,
    ) -> None:
        """Фиксирует время касания и ставит копию в очередь архивации атомарно.

        :param thread: Цепочка писем для повторного обращения.
        :param message_id: Идентификатор сообщения.
        :param sent_at: Момент отправки письма.
        :param raw: Данные до разбора.
        """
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
        """Возвращает страницу с учётом дат и статуса.

        :param day: Календарная дата.
        :param timezone: Часовой пояс расчёта.
        :param limit: Максимальное число элементов.
        :param before: Верхняя граница предыдущей страницы.
        :param day_to: Последняя дата периода.
        :param status_filter: Фильтр по состоянию обработки.
        :param followup: Данные сопровождения КП.
        :returns: История писем с указателем продолжения.
        """
        ...

    async def comparison(self, message_id: str) -> OfferComparison | None:
        """Возвращает сохранённый отбор по заявке из текущего ящика.

        :param message_id: Идентификатор сообщения.
        :returns: Сравнение предложений, если есть, иначе None.
        """
        ...

    async def attachment(self, message_id: str) -> bytes | None:
        """Возвращает PDF ответа, если вложение есть у заявки в этом ящике.

        :param message_id: Идентификатор сообщения.
        :returns: Содержимое файла, если есть, иначе None.
        """
        ...


class MailCancellations(Protocol):
    """Снимает почтовые заявки с обработки до постановки ответа в очередь."""

    async def cancel_request(self, message_id: str) -> None:
        """Отменяет заявку идемпотентно или сообщает об отсутствии либо конфликте состояния.

        :param message_id: Идентификатор сообщения.
        """
        ...


class MailDecisions(Protocol):
    """Принимает решение оператора по неопределённому или пропущенному письму."""

    async def decide(self, message_id: str, category: MailDecision) -> None:
        """Ставит заявку в очередь или сохраняет письмо без ответа.

        :param message_id: Идентификатор сообщения.
        :param category: Категория обращения.
        """
        ...


class MailListingChoices(Protocol):
    """Принимает выбор объявления из завершённого подбора."""

    async def preview_listings(self, message_id: str, picks: list[ListingPick]) -> None:
        """Ставит выбранные карточки в очередь подготовки черновика.

        :param message_id: Идентификатор сообщения.
        :param picks: Выбранные оператором объявления.
        """
        ...

    async def confirm_preview(self, message_id: str, preview_id: UUID) -> None:
        """Разрешает отправить подтверждённый оператором черновик.

        :param message_id: Идентификатор сообщения.
        :param preview_id: Идентификатор подтверждаемого предпросмотра.
        """
        ...

    async def select_listing(self, message_id: str, url: str) -> None:
        """Ставит в очередь КП только для карточки этой заявки без готового ответа.

        :param message_id: Идентификатор сообщения.
        :param url: Адрес ресурса.
        """
        ...


class MailRetries(Protocol):
    """Меняет состояние почтовых заявок для повторной обработки."""

    async def retry_failed_request(self, message_id: str) -> MailRetryResult:
        """Ставит упавшую заявку в очередь, если подготовленный ответ отсутствует.

        :param message_id: Идентификатор сообщения.
        :returns: Статус повторной обработки.
        """
        ...
