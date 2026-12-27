"""Этапы обработки письма и статусы поиска по площадкам."""

from collections.abc import Awaitable, Callable
from enum import StrEnum
from typing import TypedDict


class OfferStage(StrEnum):
    """Перечисляет этапы подготовки коммерческого предложения."""

    CLASSIFYING = "classifying"
    EXTRACTING_REQUEST = "extracting_request"
    SEARCHING = "searching"
    LOADING_LISTINGS = "loading_listings"
    ANALYZING_LISTINGS = "analyzing_listings"
    PREPARING_PHOTOS = "preparing_photos"
    CREATING_PDF = "creating_pdf"
    PREPARING_REPLY = "preparing_reply"


class ProviderSearchStatus(StrEnum):
    """Описывает состояние поиска по одной площадке."""

    SEARCHING = "searching"
    DONE = "done"
    FAILED = "failed"


class ProviderResult(TypedDict):
    """Число уникальных объявлений или отсутствие выдачи и последняя причина отказа."""

    count: int | None
    failure: str | None


ProviderResults = dict[str, ProviderResult]
ProviderProgress = dict[str, ProviderSearchStatus]
ReportProgress = Callable[[OfferStage, ProviderProgress | None], Awaitable[None]]
