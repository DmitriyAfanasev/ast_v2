"""Проверка галереи объявления с настройками почтового процесса."""

import asyncio
import logging
from time import monotonic

from app.core.config import Settings
from app.domain.photo_colors import photo_color_requirements
from app.domain.schemas import CarListing, CarSearchFilters
from app.llm.vehicle_request import (
    photo_client,
)
from app.offers.ports import PhotoReviewer
from app.services.photo_review import ReviewedPhotos
from app.services.photo_review import prepare_reviewed_photos as prepare_hybrid_photos
from app.services.result_cache import AnalysisCache

log = logging.getLogger("app.services.offer_workflow")


class _PhotoClient:
    """Ограничивает время ретуши в почтовом подборе."""

    def __init__(self, settings: Settings) -> None:
        """Создаёт клиент проверки и задаёт предел одного редактирования в секундах."""
        self.client = photo_client(settings)
        self.editor = photo_client(
            settings.model_copy(
                update={"codex_photo_timeout_seconds": settings.offer_retouch_timeout_seconds},
            ),
        )

    async def run(self, messages: list[dict[str, str]], images: list[bytes]) -> str:
        """Проверяет партию фотографий."""
        return await self.client.run(messages, images)

    async def edit_image(self, prompt: str, image: bytes) -> bytes:
        """Даёт каждому редактированию независимый срок для завершения."""
        return await self.editor.edit_image(prompt, image)


class OfferPhotos:
    """Проверяет галерею только после подтверждения кандидата и цены."""

    def __init__(
        self,
        settings: Settings,
        filters: CarSearchFilters,
        cache: AnalysisCache | None,
        review: PhotoReviewer,
    ) -> None:
        """Задаёт общий срок проверки одной машины и требования к цветам."""
        self.review = review
        self.client = _PhotoClient(settings)
        self.colors = photo_color_requirements(filters)
        self.cache = cache
        self.timeout = settings.offer_gallery_timeout_seconds
        self.mode = settings.offer_photo_mode

    async def get(self, listing: CarListing) -> ReviewedPhotos:
        """Передаёт Codex всю доступную выборку, чтобы проверить запасные обложки."""
        start = monotonic()
        full = self.mode == "codex" or self.colors.requested
        urls = list(listing.photos if full else listing.photos[:12])
        colors = self.colors.for_listing(listing)
        try:
            if self.mode == "hybrid":
                async with asyncio.timeout(self.timeout):
                    return await prepare_hybrid_photos(
                        urls,
                        self.client,
                        colors=colors,
                        cache=self.cache,
                        prioritize_cover=True,
                    )
            if self.cache:
                return await self.review(
                    urls,
                    self.client,
                    colors=colors,
                    cache=self.cache,
                )
            if self.colors.requested:
                return await self.review(urls, self.client, colors=colors)
            return await self.review(urls, self.client)
        finally:
            log.info(
                "Галерея source=%s id=%s duration_seconds=%.1f",
                listing.source,
                listing.external_id,
                monotonic() - start,
            )
