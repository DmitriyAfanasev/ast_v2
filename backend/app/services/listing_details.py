"""Загрузка подробной карточки и повтор временных отказов."""

import asyncio
import logging

import httpx

from app.domain.errors import ListingExcluded
from app.domain.listing_data import merge_listing_data
from app.domain.schemas import CarListing
from app.offers.cards.loading import ExcludedDetail
from app.providers.base import Provider, ProviderUnavailable
from app.providers.browser_profile import detail_timeout
from app.services.provider_retry import retry_delay

log = logging.getLogger("app.services.offer_cards")


async def load_detail(
    provider: Provider,
    listing: CarListing,
    semaphore: asyncio.Semaphore,
    *,
    fresh_only: bool = False,
) -> CarListing | ExcludedDetail | None:
    """Загружает карточку с повтором и сверяет её идентичность перед объединением.

    :param provider: Клиент площадки объявлений.
    :param listing: Карточка объявления.
    :param semaphore: Ограничитель числа одновременных запросов.
    :param fresh_only: Использовать ли только свежие данные.
    :returns: Карточка, причина исключения или None при отсутствии данных.
    """
    try:
        for attempt in range(3):
            try:
                async with semaphore, detail_timeout(45):
                    detail = await provider.get_listing(listing.external_id)
                break
            except (
                ProviderUnavailable,
                TimeoutError,
                httpx.NetworkError,
                httpx.TimeoutException,
            ) as exc:
                delay = retry_delay(listing.source, exc, attempt)
                if delay is None:
                    raise
                log.warning(
                    "Повтор загрузки карточки",
                    extra={
                        "event_fields": {
                            "provider": listing.source,
                            "listing_id": listing.external_id,
                            "attempt": attempt + 1,
                            "delay_seconds": delay,
                            "error": type(exc).__name__,
                        },
                    },
                )
                await asyncio.sleep(delay)
        if (detail.source, detail.external_id) != (listing.source, listing.external_id):
            log.warning(
                "Offer candidate source=%s id=%s url=%s rejected: detail identity mismatch "
                "source=%s id=%s",
                listing.source,
                listing.external_id,
                listing.source_url,
                detail.source,
                detail.external_id,
            )
            return None
        if fresh_only:
            return detail
        merged = merge_listing_data(
            listing.model_dump(mode="json"),
            detail.model_dump(mode="json"),
        )
        # get_listing возвращает подробную карточку даже без служебной метки выдачи.
        if detail.photos:
            merged["photos"] = list(detail.photos)
        return CarListing.model_validate(merged)
    except ListingExcluded as exc:
        return ExcludedDetail(str(exc))
    except Exception as exc:
        log.warning(
            "Offer candidate source=%s id=%s url=%s rejected: detail unavailable error=%s",
            listing.source,
            listing.external_id,
            listing.source_url,
            type(exc).__name__,
        )
        return None
