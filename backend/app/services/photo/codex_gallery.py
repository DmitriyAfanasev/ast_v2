"""Проверка оригиналов и выборочная ретушь Codex для почтового КП."""

import asyncio
import logging
from typing import Protocol

from app.domain.photo_colors import PhotoColorRequirements
from app.services.offer_diagnostics import describe_photo_color_rejection
from app.services.photo.gallery import ReviewedPhotos, _gallery_candidates, _review_result
from app.services.photo_review import (
    ImageEditor,
    ImageReviewer,
    RetouchFallback,
    _catalog_seats,
    _load_photo_batch,
    _needs_text_retouch,
    _verified_retouch,
    review_in_batches,
)
from app.services.photo_rules import (
    PhotoReview,
    select_photo_indexes,
    verified_body_color,
    verified_finish,
    verified_seat_color,
)
from app.services.result_cache import AnalysisCache

log = logging.getLogger(__name__)


class GalleryClient(ImageReviewer, ImageEditor, Protocol):
    """Проверяет оригиналы и редактирует выбранные снимки."""


def _needs_edit(review: PhotoReview) -> bool:
    """Выделяет номера, рекламные надписи и знаки площадок на отобранном фото."""
    return bool(review.regions or review.drom_watermark_only or _needs_text_retouch(review))


def _choose(reviews: list[PhotoReview], processed: dict[int, bytes | None]) -> list[int]:
    """Предпочитает чистые кадры и исключает снимки без подтверждения отсутствия рекламы."""
    indexes, _ = _gallery_candidates(reviews, processed)
    eligible = [
        i
        for i in indexes
        if reviews[i].text_unsafe is not None and reviews[i].dealer_brand_visible is not None
    ]
    eligible.sort(key=lambda i: i not in processed and _needs_edit(reviews[i]))
    chosen = select_photo_indexes(eligible, reviews)
    if not chosen or chosen[0] is None:
        return []
    return [i for i in chosen if i is not None]


async def _prepare_selected(
    images: list[bytes],
    reviews: list[PhotoReview],
    client: GalleryClient,
    cache: AnalysisCache | None,
) -> dict[int, bytes | None]:
    """Сначала подтверждает обложку, затем обрабатывает остальные выбранные ракурсы."""
    processed: dict[int, bytes | None] = {}
    fallback = RetouchFallback(client, cache=cache, codex_only=True)
    limit = asyncio.Semaphore(2)

    async def edit(index: int) -> None:
        """Сохраняет только проверенный результат с исходным автомобилем и ракурсом."""
        async with limit:
            result = await _verified_retouch(images[index], reviews[index], client, fallback)
            processed[index] = result.image if result.review is not None else None
            if result.image is not None and result.review is not None:
                reviews[index] = result.review

    while chosen := _choose(reviews, processed):
        pending = [i for i in chosen if i not in processed]
        if not pending:
            break
        for i in pending:
            if not _needs_edit(reviews[i]):
                processed[i] = images[i]
        cover = chosen[0]
        if cover not in processed:
            await edit(cover)
            if processed[cover] is None:
                log.warning("Повтор обработки обложки index=%s", cover)
                await edit(cover)
            continue
        async with asyncio.TaskGroup() as group:
            for i in pending:
                if i not in processed:
                    group.create_task(edit(i))
    return processed


async def prepare_reviewed_photos(
    urls: list[str],
    client: GalleryClient,
    *,
    colors: PhotoColorRequirements = PhotoColorRequirements(),
    cache: AnalysisCache | None = None,
) -> ReviewedPhotos:
    """Проверяет оригиналы до выбора кадров, исключая ретушь неподходящих машин."""
    images = await _load_photo_batch(urls[:30], set(), originals=True)
    reviews = await review_in_batches(images, client, cache=cache)
    if not _choose(reviews, {}) and any(review.review_failed for review in reviews):
        log.warning("Повтор оценки снимков без результата")
        failed = [i for i, review in enumerate(reviews) if review.review_failed]
        retried = await review_in_batches([images[i] for i in failed], client)
        for i, review in zip(failed, retried, strict=True):
            reviews[i] = review
    paint = verified_body_color(reviews) if colors.body.requested else None
    seats = verified_seat_color(reviews) if colors.interior.requested else None
    finish = verified_finish(reviews, paint)
    catalog = _catalog_seats(colors, reviews) if not seats and colors.catalog_interior else None
    if colors.requested and describe_photo_color_rejection(colors, paint, seats or catalog, finish):
        return ReviewedPhotos(
            [],
            verified_body_color=paint,
            verified_interior_color=seats,
            finish=finish,
        )
    processed = await _prepare_selected(images, reviews, client, cache)
    ready = [i for i, image in processed.items() if image is not None]
    chosen = select_photo_indexes(sorted(ready), reviews)
    result = _review_result(len(urls), reviews, chosen, processed, paint, seats, finish)
    result.catalog_interior_color = catalog
    return result
