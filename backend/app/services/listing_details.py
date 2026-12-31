"""Загрузка подробной карточки и повтор временных отказов."""

import asyncio
import logging

import httpx
from pydantic import ValidationError

from app.domain.errors import InvalidListing, ListingExcluded
from app.domain.listing_data import merge_listing_data
from app.domain.schemas import CarListing
from app.offers.cards.loading import ExcludedDetail
from app.offers.search.contracts import Provider, ProviderUnavailable
from app.providers.browser_profile import detail_timeout
from app.services.provider_retry import retry_delay

log = logging.getLogger("app.services.offer_cards")


async def _fetch_with_retry(
    provider: Provider,
    listing: CarListing,
    semaphore: asyncio.Semaphore,
) -> CarListing:
    """Читает карточку с отдельным тайм-аутом на попытку и паузой вне семафора.

    :param provider: Клиент площадки.
    :param listing: Карточка выдачи с идентификатором объявления.
    :param semaphore: Общий лимит одновременных загрузок.
    :returns: Подробная карточка до сверки с выдачей.
    :raises ProviderUnavailable: Повтор недоступен или попытки исчерпаны.
    :raises TimeoutError: Последняя попытка превысила срок ожидания.
    :raises httpx.HTTPError: Не удалось получить ответ площадки.
    :raises InvalidListing: Площадка отклонила или исключила объявление.
    """
    attempt = 0
    while True:
        try:
            async with semaphore, detail_timeout(45):
                return await provider.get_listing(listing.external_id)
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
            attempt += 1
            await asyncio.sleep(delay)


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
        detail = await _fetch_with_retry(provider, listing, semaphore)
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
        expected = isinstance(
            exc,
            (ProviderUnavailable, InvalidListing, TimeoutError, httpx.HTTPError, ValidationError),
        )
        log.warning(
            "Не удалось загрузить карточку, кандидат пропущен",
            exc_info=not expected,
            extra={
                "event_fields": {
                    "operation": "load_detail",
                    "provider": listing.source,
                    "listing_id": listing.external_id,
                    "error": type(exc).__name__,
                },
            },
        )
        return None
