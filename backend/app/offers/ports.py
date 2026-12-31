"""Зависимости подбора, заменяемые независимо для каждой заявки."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol, runtime_checkable

from app.domain.mail_thread import EmailSearchRequest
from app.domain.offer_calculation import VatStatus
from app.domain.photo_colors import PhotoColorRequirements
from app.domain.reviewed_photos import ReviewedPhotos
from app.domain.schemas import CarListing, CarSearchFilters
from app.offers.cache import AnalysisCache
from app.offers.models import OfferCandidate
from app.offers.search.contracts import ProviderFactory


class CompletionClient(Protocol):
    """Описывает текстовый клиент модели."""

    async def complete(self, messages: list[dict[str, str]]) -> str:
        """Возвращает текст ответа на сообщения.

        :param messages: Сообщения в порядке обработки.
        :returns: Текст ответа модели.
        """
        ...


class StructuredClient(Protocol):
    """Описывает клиент структурированного ответа модели."""

    async def complete_structured(self, messages: list[dict[str, str]], schema: dict) -> str:
        """Возвращает JSON-ответ по схеме.

        :param messages: Сообщения в порядке обработки.
        :param schema: Схема структурированного ответа.
        :returns: Структурированный ответ модели в формате JSON.
        """
        ...


class ImageReviewer(Protocol):
    """Описывает клиент модели, принимающий изображения и инструкцию."""

    async def run(self, messages: list[dict[str, str]], images: list[bytes]) -> str:
        """Возвращает ответ модели по инструкции и приложенным изображениям.

        :param messages: Сообщения в порядке обработки.
        :param images: Снимки в порядке обработки.
        :returns: Текст результата выполнения.
        """
        ...


@runtime_checkable
class ImageEditor(Protocol):
    """Описывает дополнительную возможность отредактировать фотографию."""

    async def edit_image(self, prompt: str, image: bytes) -> bytes:
        """Возвращает растровый результат ретуши.

        :param prompt: Инструкция для модели.
        :param image: Обрабатываемый снимок.
        :returns: Содержимое обработанного изображения.
        """
        ...


class GalleryClient(ImageReviewer, ImageEditor, Protocol):
    """Проверяет оригиналы и редактирует выбранные снимки."""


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
        """Анализирует описание с необязательным кэшем результата.

        :param listing: Карточка объявления.
        :param client: Клиент структурированных запросов к модели.
        :param cache: Кэш анализа или None для работы без кэша.
        :returns: Карточка с уточнениями и статус НДС.
        """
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
        """Проверяет цвета и выбирает пригодные для документа фотографии.

        :param urls: Адреса ресурсов в порядке обхода.
        :param client: Клиент проверки и ретуши фотографий.
        :param colors: Требования к цвету кузова и салона.
        :param cache: Кэш анализа или None для работы без кэша.
        :returns: Снимки с результатами проверки.
        """
        ...


class TextClient(CompletionClient, StructuredClient, Protocol):
    """Извлекает текст и структурированные характеристики одной моделью."""


@dataclass(frozen=True)
class OfferClients:
    """Общие клиенты почтового процесса с отдельными бюджетами времени.

    :ivar extraction: Клиент извлечения условий заявки.
    :ivar engine: Клиент уточнения характеристик двигателя.
    :ivar analysis: Клиент анализа текста объявления.
    :ivar photos: Клиент проверки и ретуши фотографий.
    """

    extraction: TextClient
    engine: StructuredClient
    analysis: StructuredClient
    photos: GalleryClient


@dataclass
class OfferAdapters:
    """Объединяет операции ввода-вывода автоматического подбора и подготовки документа.

    :ivar extract: Извлечение параметров заявки.
    :ivar provider: Фабрика клиентов площадок.
    :ivar analyze: Операция анализа объявления.
    :ivar review: Операция проверки фотографий кандидата.
    :ivar render: Формирование PDF.
    :ivar clients: Клиенты внешних сервисов.
    """

    extract: RequestExtractor
    provider: ProviderFactory
    analyze: ListingAnalyzer
    review: PhotoReviewer
    render: OfferRenderer
    clients: OfferClients | None = None
