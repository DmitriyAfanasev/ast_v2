"""HTTP-схемы почты."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.domain.offer_calculation import OfferCalculation
from app.domain.seller_type import SellerType
from app.mail.models import FollowupStatus, MailDecision
from app.mail.review import ListingPick, OfferBatch, ReviewGroup
from app.offers.progress import OfferStage, ProviderProgress


class MailCancelRequest(BaseModel):
    """Содержит идентификатор письма для отмены поиска.

    :ivar message_id: Идентификатор сообщения.
    """

    message_id: str = Field(min_length=1, max_length=1000)


class MailCancelResponse(BaseModel):
    """Подтверждает снятие заявки с обработки.

    :ivar status: Состояние обработки.
    """

    status: Literal["cancelled"] = "cancelled"


class MailDecisionRequest(BaseModel):
    """Содержит идентификатор письма и выбранный оператором тип.

    :ivar message_id: Идентификатор сообщения.
    :ivar category: Категория обращения.
    """

    message_id: str = Field(min_length=1, max_length=1000)
    category: MailDecision


class MailDecisionResponse(BaseModel):
    """Подтверждает постановку в очередь или присвоение статуса «Не заявка».

    :ivar status: Состояние обработки.
    """

    status: Literal["pending_processing", "ignored_other"]


class MailListingChoiceRequest(BaseModel):
    """Связывает конкретное объявление с исходной почтовой заявкой.

    :ivar message_id: Идентификатор сообщения.
    :ivar listing_url: Ссылка на объявление.
    """

    message_id: str = Field(min_length=1, max_length=1000)
    listing_url: str = Field(min_length=1, max_length=4096)


class MailPreviewRequest(BaseModel):
    """Выбранные карточки для расчёта без отправки клиенту.

    :ivar message_id: Идентификатор сообщения.
    :ivar picks: Выбранные оператором объявления.
    """

    message_id: str = Field(min_length=1, max_length=1000)
    picks: list[ListingPick] = Field(min_length=1)


class MailConfirmRequest(BaseModel):
    """Подтверждение отправки конкретной версии расчёта.

    :ivar message_id: Идентификатор сообщения.
    :ivar preview_id: Идентификатор подтверждаемого предпросмотра.
    """

    message_id: str = Field(min_length=1, max_length=1000)
    preview_id: UUID


class MailListingChoiceResponse(BaseModel):
    """Подтверждает постановку выбранного объявления в очередь подготовки КП.

    :ivar status: Состояние обработки.
    """

    status: Literal["pending_processing"] = "pending_processing"


class MailRetryRequest(BaseModel):
    """Содержит идентификатор письма для повторной обработки.

    :ivar message_id: Идентификатор сообщения.
    """

    message_id: str = Field(min_length=1, max_length=1000)


class MailRetryResponse(BaseModel):
    """Сообщает статус повторной обработки письма.

    :ivar status: Состояние обработки.
    """

    status: str


class ProviderSearchResult(BaseModel):
    """Результат одной площадки с учётом всех этапов подбора.

    :ivar count: Число объявлений или None при отсутствии выдачи.
    :ivar failure: Причина отказа.
    """

    count: int | None = Field(ge=0)
    failure: str | None


class MailFollowupHistory(BaseModel):
    """Показывает ход сопровождения без служебных идентификаторов и заголовков.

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


class MailComparedListing(BaseModel):
    """Показывает сотруднику цену и решение по конкретному объявлению.

    :ivar vehicle: Обозначение автомобиля.
    :ivar source: Источник данных.
    :ivar external_id: Идентификатор во внешнем источнике.
    :ivar title: Заголовок для отображения.
    :ivar url: Адрес ресурса.
    :ivar price_rub: Цена предложения в рублях.
    :ivar offer_rub: Цена КП в рублях.
    :ivar reason: Причина принятого решения.
    :ivar selected: Выбран ли вариант для КП.
    """

    vehicle: str
    source: str
    external_id: str
    title: str
    url: str | None
    price_rub: str | None
    offer_rub: str | None
    reason: str | None
    selected: bool


class MailComparison(BaseModel):
    """Возвращает размер выдачи и доступные решения по позициям заявки.

    :ivar found: Число найденных объявлений.
    :ivar partial: Доступна ли только часть данных.
    :ivar listings: Карточки объявлений для обработки.
    """

    found: int = Field(ge=0)
    partial: bool
    listings: list[MailComparedListing]


class MailSearchParameter(BaseModel):
    """Показывает одно условие с единицей измерения.

    :ivar label: Подпись для отображения.
    :ivar value: Исходное значение для проверки.
    """

    label: str
    value: str


class MailVehicleParameters(BaseModel):
    """Объединяет условия поиска одного автомобиля.

    :ivar vehicle: Обозначение автомобиля.
    :ivar fields: Поля для обработки.
    """

    vehicle: str
    fields: list[MailSearchParameter]


class MailHistoryItem(BaseModel):
    """Описывает одно письмо в истории обработки.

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
    processing_error: str | None = None
    review_groups: list[ReviewGroup] = Field(default_factory=list)
    manual_preview: OfferBatch | None = None
    processing_stage: OfferStage | None = None
    search_providers: ProviderProgress | None = None
    search_results: dict[str, ProviderSearchResult] | None = None
    extracted_parameters: list[MailVehicleParameters | None] | None = None
    search_conditions: list[MailVehicleParameters] = Field(default_factory=list)
    has_comparison: bool = False
    processing_started_at: datetime | None = None
    processing_finished_at: datetime | None = None
    search_started_at: datetime | None = None
    search_finished_at: datetime | None = None
    category: str | None
    sender: str | None
    manager_email: str | None = None
    subject: str | None
    request_text: str | None
    response_text: str | None
    response_has_pdf: bool | None
    listing_url: str | None
    seller_type: SellerType | None = None
    calculation: OfferCalculation | None = None
    received_at: datetime | None
    received_at_source: str | None
    sent_at: datetime | None
    outgoing_state: str | None
    followup: MailFollowupHistory | None = None


class MailHistoryResponse(BaseModel):
    """Содержит страницу истории писем и сводные счётчики.

    :ivar items: Элементы выборки.
    :ivar total: Общее число записей.
    :ivar requests: Число заявок.
    :ivar sent: Число отправленных сообщений.
    :ivar needs_attention: Требуется ли внимание оператора.
    :ivar next_cursor: Курсор продолжения или None для последней страницы.
    """

    items: list[MailHistoryItem]
    total: int
    requests: int
    sent: int
    needs_attention: int
    next_cursor: str | None
