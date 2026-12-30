"""Контракты поиска объявлений и отказа подготовки КП."""

from collections.abc import Callable

from app.domain.schemas import CarListing
from app.providers.base import Provider


class OfferPreparationError(RuntimeError):
    """Причина сбоя подготовки КП, пригодная для отображения в истории писем."""


type SearchResult = tuple[Provider, list[CarListing]]
type ProviderFactory = Callable[[str], Provider]
