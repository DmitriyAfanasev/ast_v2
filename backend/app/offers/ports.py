"""Зависимости подбора, заменяемые независимо для каждой заявки."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

from app.domain.offer_calculation import VatStatus
from app.domain.photo_colors import PhotoColorRequirements
from app.domain.schemas import CarListing, CarSearchFilters
from app.llm.codex_cli import CompletionClient
from app.llm.listing_analysis import StructuredClient
from app.llm.vehicle_request import EmailSearchRequest
from app.offers.models import OfferCandidate
from app.offers.search.contracts import ProviderFactory
from app.services.photo.gallery import ReviewedPhotos
from app.services.photo.gallery_edits import GalleryClient
from app.services.result_cache import AnalysisCache

type RequestExtractor = Callable[
    [str | EmailSearchRequest, CompletionClient], Awaitable[CarSearchFilters]
]
type OfferRenderer = Callable[[OfferCandidate, Decimal, list[bytes | None]], bytes]


class ListingAnalyzer(Protocol):
    """Дополняет карточку и определяет статус НДС."""

    async def __call__(
        self,
        listing: CarListing,
        client: StructuredClient,
        cache: AnalysisCache | None = None,
    ) -> tuple[CarListing, VatStatus]:
        """Анализирует описание с необязательным кэшем результата."""
        ...


class PhotoReviewer(Protocol):
    """Подготавливает галерею кандидата."""

    async def __call__(
        self,
        urls: list[str],
        client: GalleryClient,
        *,
        colors: PhotoColorRequirements = ...,
        cache: AnalysisCache | None = None,
    ) -> ReviewedPhotos:
        """Проверяет цвета и выбирает пригодные для документа фотографии."""
        ...


@dataclass
class OfferAdapters:
    """Объединяет операции ввода-вывода автоматического подбора и подготовки документа."""

    extract: RequestExtractor
    provider: ProviderFactory
    analyze: ListingAnalyzer
    review: PhotoReviewer
    render: OfferRenderer
