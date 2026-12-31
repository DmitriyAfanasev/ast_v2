"""Результаты операций личного кабинета с почтовыми заявками."""

from datetime import datetime
from enum import StrEnum
from typing import Literal, TypedDict

from app.domain.offer_calculation import OfferCalculation
from app.domain.seller_type import SellerType
from app.mail.review import OfferBatch, ReviewGroup
from app.mail.search_parameters import VehicleParameters
from app.offers.progress import ProviderResults

MailHistoryStatus = Literal[
    "all",
    "ignored_other",
    "classification_uncertain",
    "pending_processing",
    "processing",
    "queued",
    "sent",
    "processing_error",
    "no_offer",
]

NO_OFFER_STATUS = "no_offer"
RESEND_UNCONFIRMED = "После повторной отправки ответ не найден. Проверьте доставку вручную."


class MailDecision(StrEnum):
    """Определяет ручной выбор типа обращения до запуска поиска.

    :cvar REQUEST: Заявка на подбор.
    :cvar OTHER: Прочее обращение.
    """

    REQUEST = "request"
    OTHER = "other"


class MailRetryResult(StrEnum):
    """Описывает итог попытки поставить почтовую заявку в очередь.

    :cvar QUEUED: Ожидание в очереди.
    :cvar NOT_FOUND: Запись не найдена.
    :cvar MAILBOX_CHANGED: Поколение ящика изменилось.
    :cvar MAILBOX_UNAVAILABLE: Ящик недоступен.
    :cvar NOT_RETRYABLE: Повтор операции недопустим.
    """

    QUEUED = "queued"
    NOT_FOUND = "not_found"
    MAILBOX_CHANGED = "mailbox_changed"
    MAILBOX_UNAVAILABLE = "mailbox_unavailable"
    NOT_RETRYABLE = "not_retryable"


class FollowupStatus(StrEnum):
    """Состояние сопровождения отправленного КП в истории почты.

    :cvar WAITING: Ожидание ответа.
    :cvar FIRST: Первое обращение.
    :cvar SECOND: Второе обращение.
    :cvar ANSWERED: Ответ получен.
    :cvar REPLACEMENT: Замена предложения.
    :cvar CORRECTION: Исправление предложения.
    :cvar STOPPED: Сопровождение остановлено.
    :cvar ERROR: Ошибка операции.
    """

    WAITING = "waiting"
    FIRST = "first"
    SECOND = "second"
    ANSWERED = "answered"
    REPLACEMENT = "replacement"
    CORRECTION = "correction"
    STOPPED = "stopped"
    ERROR = "error"


type FollowupFilter = FollowupStatus | Literal["all", "unanswered"]


class FollowupHistory(TypedDict):
    """Подтверждённые события и план по одной почтовой заявке.

    :ivar status: Состояние обработки.
    :ivar first_at: Момент первого напоминания.
    :ivar second_at: Момент второго напоминания.
    :ivar answer_at: Момент получения ответа.
    :ivar replacement_at: Момент замены предложения.
    :ivar answer: Ответ на обращение.
    :ivar next_at: Время следующего действия.
    :ivar stopped_at: Момент остановки сопровождения.
    :ivar stop_reason: Причина остановки сопровождения.
    :ivar error: Сведения о сбое.
    :ivar error_at: Момент возникновения ошибки.
    """

    status: FollowupStatus
    first_at: datetime | None
    second_at: datetime | None
    answer_at: datetime | None
    replacement_at: datetime | None
    answer: str | None
    next_at: datetime | None
    stopped_at: datetime | None
    stop_reason: str | None
    error: str | None
    error_at: datetime | None


class MailHistoryEntry(TypedDict):
    """Содержит данные одной почтовой заявки для истории.

    :ivar message_id: Идентификатор сообщения.
    :ivar uid: Номер письма в текущем поколении ящика.
    :ivar status: Состояние обработки.
    :ivar processing_error: Описание ошибки обработки.
    :ivar review_groups: Группы вариантов для ручного выбора.
    :ivar manual_preview: Предпросмотр ручного подбора.
    :ivar processing_stage: Текущий этап обработки.
    :ivar search_providers: Состояния поисковых площадок.
    :ivar search_results: Результаты поиска по площадкам.
    :ivar extracted_parameters: Параметры, извлечённые из письма.
    :ivar search_conditions: Условия выполненного поиска.
    :ivar has_comparison: Сохранено ли сравнение объявлений.
    :ivar processing_started_at: Момент начала обработки.
    :ivar processing_finished_at: Момент завершения обработки.
    :ivar search_started_at: Момент начала поиска.
    :ivar search_finished_at: Момент окончания поиска.
    :ivar category: Категория обращения.
    :ivar sender: Адрес отправителя письма.
    :ivar manager_email: Электронная почта менеджера.
    :ivar subject: Тема письма.
    :ivar request_text: Текст входящего обращения.
    :ivar response_text: Текст подготовленного ответа.
    :ivar response_has_pdf: Есть ли в ответе PDF.
    :ivar listing_url: Ссылка на объявление.
    :ivar seller_type: Категория продавца.
    :ivar calculation: Расчёт итоговой стоимости.
    :ivar received_at: Время получения письма сервером.
    :ivar received_at_source: Источник времени получения письма.
    :ivar sent_at: Момент отправки письма.
    :ivar outgoing_state: Состояние очереди отправки.
    :ivar followup: Данные сопровождения КП.
    """

    message_id: str
    uid: int
    status: str
    processing_error: str | None
    review_groups: list[ReviewGroup]
    manual_preview: OfferBatch | None
    processing_stage: str | None
    search_providers: dict[str, str] | None
    search_results: ProviderResults | None
    extracted_parameters: list[VehicleParameters | None] | None
    search_conditions: list[VehicleParameters]
    has_comparison: bool
    processing_started_at: datetime | None
    processing_finished_at: datetime | None
    search_started_at: datetime | None
    search_finished_at: datetime | None
    category: str | None
    sender: str | None
    manager_email: str | None
    subject: str | None
    request_text: str | None
    response_text: str | None
    response_has_pdf: bool | None
    listing_url: str | None
    seller_type: SellerType | None
    calculation: OfferCalculation | None
    received_at: datetime | None
    received_at_source: str | None
    sent_at: datetime | None
    outgoing_state: str | None
    followup: FollowupHistory | None


class MailHistoryPage(TypedDict):
    """Содержит страницу истории, курсор и счётчики за выбранный период.

    :ivar items: Элементы выборки.
    :ivar total: Общее число записей.
    :ivar requests: Число заявок.
    :ivar sent: Число отправленных сообщений.
    :ivar needs_attention: Требуется ли внимание оператора.
    :ivar next_cursor: Курсор продолжения или None для последней страницы.
    """

    items: list[MailHistoryEntry]
    total: int
    requests: int
    sent: int
    needs_attention: int
    next_cursor: str | None
