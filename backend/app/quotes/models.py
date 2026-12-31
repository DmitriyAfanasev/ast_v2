"""Независимые от транспорта данные заявки на коммерческое предложение."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Literal
from uuid import UUID

from app.domain.quote_contacts import QuoteContacts

RequestSource = Literal["browser", "telegram", "max"]


class Status(StrEnum):
    """Описывает состояние заявки.

    :cvar QUEUED: Ожидание в очереди.
    :cvar PROCESSING: Заявка обрабатывается.
    :cvar READY: КП готово.
    :cvar FAILED: Операция завершилась ошибкой.
    """

    QUEUED = "queued"
    PROCESSING = "processing"
    READY = "ready"
    FAILED = "failed"


class QuoteBranding(StrEnum):
    """Определяет оформление предложения.

    :cvar AST: Оформление AST.
    :cvar ANONYMOUS: Обезличенное оформление.
    """

    AST = "ast"
    ANONYMOUS = "anonymous"


class QuoteStage(StrEnum):
    """Описывает этап обработки заявки.

    :cvar LOADING_LISTING: Загрузка карточки.
    :cvar ANALYZING_LISTING: Анализ карточки.
    :cvar PREPARING_PHOTOS: Подготовка снимков.
    :cvar CREATING_PDF: Формирование документа.
    :cvar SAVING_PDF: Сохранение файла КП.
    """

    LOADING_LISTING = "loading_listing"
    ANALYZING_LISTING = "analyzing_listing"
    PREPARING_PHOTOS = "preparing_photos"
    CREATING_PDF = "creating_pdf"
    SAVING_PDF = "saving_pdf"


@dataclass(frozen=True)
class Quote:
    """Содержит независимое от транспорта состояние заявки.

    :ivar id: Уникальный идентификатор записи.
    :ivar url: Ссылка на выбранное объявление.
    :ivar platform: Площадка объявления.
    :ivar status: Состояние обработки.
    :ivar attempt: Номер попытки обработки.
    :ivar created_at: Момент создания записи.
    :ivar updated_at: Момент последнего изменения.
    :ivar error: Причина сбоя или None при отсутствии ошибки.
    :ivar result_key: Ключ PDF или None до сохранения документа.
    :ivar vehicle_make: Марка автомобиля.
    :ivar vehicle_model: Модель автомобиля.
    :ivar vehicle_year: Год выпуска автомобиля.
    :ivar manual_price_rub: Цена менеджера в рублях или None для расчёта.
    :ivar equipment: Опции оснащения автомобиля.
    :ivar branding: Вариант оформления КП.
    :ivar processing_stage: Текущий этап обработки.
    :ivar processing_started_at: Момент начала обработки.
    :ivar search_finished_at: Момент окончания поиска.
    :ivar processing_finished_at: Момент завершения обработки.
    :ivar photo_seconds: Длительность подготовки снимков в секундах.
    :ivar contacts: Контакты менеджера или None без персональных данных.
    :ivar include_company_details: Добавлять ли страницу с реквизитами компании.
    """

    id: UUID
    url: str
    platform: str
    status: Status
    attempt: int
    created_at: datetime
    updated_at: datetime
    error: str | None = None
    result_key: str | None = None
    vehicle_make: str | None = None
    vehicle_model: str | None = None
    vehicle_year: int | None = None
    manual_price_rub: Decimal | None = None
    equipment: list[str] | None = None
    branding: QuoteBranding = QuoteBranding.AST
    processing_stage: QuoteStage | None = None
    processing_started_at: datetime | None = None
    search_finished_at: datetime | None = None
    processing_finished_at: datetime | None = None
    photo_seconds: int | None = None
    contacts: QuoteContacts | None = None
    include_company_details: bool = False
    request_source: RequestSource | None = None


@dataclass(frozen=True)
class VehicleInfo:
    """Содержит марку, модель и год выбранного автомобиля.

    :ivar make: Марка автомобиля.
    :ivar model: Модель автомобиля.
    :ivar year: Год выпуска автомобиля.
    """

    make: str
    model: str
    year: int | None = None


@dataclass(frozen=True)
class PreparedQuote:
    """Содержит PDF предложения и сведения об автомобиле.

    :ivar content: Содержимое документа.
    :ivar vehicle: Сведения об автомобиле или None, если их нет.
    """

    content: bytes
    vehicle: VehicleInfo | None = None


class QuoteError(Exception):
    """Безопасное для пользователя описание ожидаемой ошибки обработки.

    :ivar temporary: Допустим ли повтор после временного сбоя.
    """

    def __init__(self, message: str, *, temporary: bool = False) -> None:
        """Сохраняет безопасное сообщение и признак временной ошибки.

        :param message: Безопасное для пользователя описание ошибки.
        :param temporary: Допустим ли повтор после временного сбоя.
        """
        super().__init__(message)
        self.temporary = temporary


class EquipmentVersionConflict(Exception):
    """Сообщает, что PDF изменился после открытия редактора."""
