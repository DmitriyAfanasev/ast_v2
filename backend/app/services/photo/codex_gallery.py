"""Проверка оригиналов и выборочная ретушь Codex для почтового КП."""

import logging
from time import monotonic

from app.domain.photo_colors import PhotoColorRequirements
from app.offers.batch_tasks import gather_batch
from app.offers.diagnostics.report import describe_photo_color_rejection
from app.offers.ports import GalleryClient
from app.services.photo.gallery import ReviewedPhotos, gallery_candidates, review_result
from app.services.photo.gallery_edits import Edit, edit_selected
from app.services.photo.inspection import review_images, review_in_batches
from app.services.photo.retouch import needs_text_retouch
from app.services.photo_review import catalog_seats, load_photo_batch
from app.services.photo_rules import (
    PhotoReview,
    select_photo_indexes,
    verified_body_color,
    verified_finish,
    verified_seat_color,
)
from app.services.result_cache import AnalysisCache

log = logging.getLogger(__name__)


async def _screen(
    images: list[bytes],
    client: GalleryClient,
    cache: AnalysisCache | None,
) -> list[PhotoReview]:
    """Оценивает до 16 оригиналов одним вызовом CLI с повтором малыми группами при сбое.

    :param images: Снимки в порядке обработки.
    :param client: Клиент проверки и ретуши фотографий.
    :param cache: Кэш анализа или None для работы без кэша.
    :returns: Оценки в порядке фотографий.
    """
    try:
        return await review_images(images, client, cache=cache)
    except (OSError, ValueError, RuntimeError) as error:
        log.warning("Повтор оценки галереи малыми группами error=%s", type(error).__name__)
        return await review_in_batches(images, client, cache=cache)


def _needs_edit(review: PhotoReview) -> bool:
    """Выделяет номера, рекламные надписи и знаки площадок на отобранном фото.

    :param review: Оценка снимка.
    :returns: True, если снимку нужна обработка.
    """
    return bool(review.regions or review.drom_watermark_only or needs_text_retouch(review))


def _choose(reviews: list[PhotoReview], processed: dict[int, bytes | None]) -> list[int]:
    """Предпочитает чистые кадры и исключает снимки без подтверждения отсутствия рекламы.

    :param reviews: Результаты проверки снимков.
    :param processed: Уже обработанные элементы.
    :returns: Позиции выбранных элементов.
    """
    indexes, _ = gallery_candidates(reviews, processed)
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
    """Проверяет выбранные ракурсы вместе и заменяет отклонённые из той же галереи.

    :param images: Снимки в порядке обработки.
    :param reviews: Результаты проверки снимков.
    :param client: Клиент проверки и ретуши фотографий.
    :param cache: Кэш анализа или None для работы без кэша.
    :returns: Обработанные снимки по индексам или None при отказе.
    """
    processed: dict[int, bytes | None] = {}
    while chosen := _choose(reviews, processed):
        pending = [i for i in chosen if i not in processed]
        if not pending:
            break
        edits = []
        for i in pending:
            if _needs_edit(reviews[i]):
                edits.append(Edit(i, images[i], reviews[i]))
            else:
                processed[i] = images[i]
        processed.update(await edit_selected(edits, client, cache))
        cover = chosen[0]
        if processed[cover] is None:
            log.warning("Повтор обработки обложки index=%s", cover)
            retry = Edit(cover, images[cover], reviews[cover])
            processed.update(await edit_selected([retry], client, cache))
    return processed


async def prepare_reviewed_photos(
    urls: list[str],
    client: GalleryClient,
    *,
    colors: PhotoColorRequirements = PhotoColorRequirements(),
    cache: AnalysisCache | None = None,
) -> ReviewedPhotos:
    """Проверяет оригиналы до выбора кадров, исключая ретушь неподходящих машин.

    :param urls: Адреса ресурсов в порядке обхода.
    :param client: Клиент проверки и ретуши фотографий.
    :param colors: Требования к цвету кузова и салона.
    :param cache: Кэш анализа или None для работы без кэша.
    :returns: Снимки с результатами проверки.
    """
    images = await load_photo_batch(urls[:30], set(), originals=True)
    start = monotonic()
    batches = await gather_batch(
        *(_screen(images[i : i + 16], client, cache) for i in range(0, len(images), 16))
    )
    reviews = [review for batch in batches for review in batch]
    log.info("Оценка оригиналов count=%s duration_seconds=%.1f", len(images), monotonic() - start)
    paint = verified_body_color(reviews) if colors.body.requested else None
    seats = verified_seat_color(reviews) if colors.interior.requested else None
    finish = verified_finish(reviews, paint)
    catalog = catalog_seats(colors, reviews) if not seats and colors.catalog_interior else None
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
    result = review_result(len(urls), reviews, chosen, processed, paint, seats, finish)
    result.catalog_interior_color = catalog
    return result
