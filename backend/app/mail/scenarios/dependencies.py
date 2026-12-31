"""Зависимости обработки почтовой заявки."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from app.core.config import OfferPricing, Settings
from app.domain.schemas import CarListing
from app.domain.seller_exclusions import SellerExclusions
from app.mail.messages import IncomingMail
from app.offers.location import ReadAvitoListing
from app.offers.modification_review import ModificationCatalog
from app.offers.ports import CompletionClient, OfferAdapters
from app.offers.search.contracts import ProviderFactory
from app.offers.trim_review import TrimCatalog
from app.quotes.ports import Cache

type NotifyManualSearch = Callable[[IncomingMail, str], Awaitable[None]]


@dataclass(frozen=True)
class MailProcessing:
    """Объединяет зависимости обработки почтовой заявки.

    :ivar settings: Настройки почтового процесса и ограничения времени поиска.
    :ivar pricing: Ставка НДС и параметры наценки для расчёта КП.
    :ivar classifier: Клиент определения категории входящего письма.
    :ivar seller_exclusions: Источник исключений продавцов или None для пустого списка.
    :ivar trim_catalog: Справочник комплектаций для проверки кандидатов.
    :ivar result_cache: Необязательный кэш разбора письма и анализа карточек.
    :ivar provider_factory: Фабрика площадок или None для стандартного набора.
    :ivar read_avito: Загрузка оригинала объявления для сверки местоположения.
    :ivar modification_catalog: Источник сведений о модификациях автомобиля.
    :ivar read_listing: Загрузка выбранной карточки или None, если ручной выбор недоступен.
    :ivar adapters: Операции подбора или None для стандартной сборки.
    :ivar notify_manual_search: Отправка уведомления или None для отключения уведомлений.
    :ivar storage_errors: Ошибки, передаваемые воркеру без фиксации исхода письма.
    """

    settings: Settings
    pricing: OfferPricing
    classifier: CompletionClient
    seller_exclusions: SellerExclusions | None = None
    trim_catalog: TrimCatalog | None = None
    result_cache: Cache | None = None
    provider_factory: ProviderFactory | None = None
    read_avito: ReadAvitoListing | None = None
    modification_catalog: ModificationCatalog | None = None
    read_listing: Callable[[str], Awaitable[CarListing]] | None = None
    adapters: OfferAdapters | None = None
    notify_manual_search: NotifyManualSearch | None = None
    storage_errors: tuple[type[Exception], ...] = ()
