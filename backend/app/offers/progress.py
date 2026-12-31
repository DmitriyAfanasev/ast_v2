"""Этапы обработки письма и статусы поиска по площадкам."""

from collections.abc import Awaitable, Callable
from enum import StrEnum
from typing import TypedDict


class OfferStage(StrEnum):
    """Перечисляет этапы подготовки коммерческого предложения.

    :cvar CLASSIFYING: Классификация письма.
    :cvar EXTRACTING_REQUEST: Извлечение требований.
    :cvar SEARCHING: Поиск предложений.
    :cvar LOADING_LISTINGS: Загрузка объявлений.
    :cvar ANALYZING_LISTINGS: Анализ объявлений.
    :cvar PREPARING_PHOTOS: Подготовка снимков.
    :cvar CREATING_PDF: Формирование документа.
    :cvar PREPARING_REPLY: Подготовка ответа.
    """

    CLASSIFYING = "classifying"
    EXTRACTING_REQUEST = "extracting_request"
    SEARCHING = "searching"
    LOADING_LISTINGS = "loading_listings"
    ANALYZING_LISTINGS = "analyzing_listings"
    PREPARING_PHOTOS = "preparing_photos"
    CREATING_PDF = "creating_pdf"
    PREPARING_REPLY = "preparing_reply"


class ProviderSearchStatus(StrEnum):
    """Описывает состояние поиска по одной площадке.

    :cvar SEARCHING: Поиск предложений.
    :cvar DONE: Обработка завершена.
    :cvar FAILED: Операция завершилась ошибкой.
    """

    SEARCHING = "searching"
    DONE = "done"
    FAILED = "failed"


class ProviderResult(TypedDict):
    """Число уникальных объявлений или отсутствие выдачи и последняя причина отказа.

    :ivar count: Число уникальных объявлений или None при отсутствии выдачи.
    :ivar failure: Причина отказа или None при успешном поиске.
    """

    count: int | None
    failure: str | None


class ComparedListing(TypedDict):
    """Снимок объявления и фактического решения для одной позиции заявки.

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


class OfferComparison(TypedDict):
    """Результаты отбора, включая частично восстановленные сведения старых заявок.

    :ivar found: Число найденных объявлений.
    :ivar partial: Доступна ли только часть данных.
    :ivar listings: Карточки объявлений для обработки.
    """

    found: int
    partial: bool
    listings: list[ComparedListing]


ProviderResults = dict[str, ProviderResult]
ProviderProgress = dict[str, ProviderSearchStatus]
ReportProgress = Callable[[OfferStage, ProviderProgress | None], Awaitable[None]]
