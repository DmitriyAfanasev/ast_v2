"""Зависимости обработки почтовой заявки."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from app.core.config import OfferPricing, Settings
from app.domain.schemas import CarListing
from app.domain.seller_exclusions import SellerExclusions
from app.llm.codex_cli import CompletionClient
from app.offers.ports import OfferAdapters
from app.offers.search.contracts import ProviderFactory
from app.quotes.ports import Cache
from app.services.modification_review import ModificationCatalog
from app.services.offer_location import ReadAvitoListing
from app.services.trim_review import TrimCatalog


@dataclass(frozen=True)
class MailProcessing:
    """Общие для обработки писем параметры и клиент классификации."""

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
