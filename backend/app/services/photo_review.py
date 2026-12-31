"""Проверка цветов и подготовка галереи для КП."""

import asyncio
import logging
from contextlib import ExitStack
from dataclasses import dataclass, replace
from time import monotonic
from urllib.parse import urlsplit

import cv2
import httpx

from app.documents.drom_watermark import remove_drom_watermark
from app.documents.photos import proposal_photo
from app.domain.photo_colors import PhotoColorRequirements
from app.offers.ports import ImageEditor, ImageReviewer
from app.services.cover_cache import CoverCache
from app.services.photo import inspection
from app.services.photo.cover import ProcessedPhotos as ProcessedPhotos
from app.services.photo.cover import process_selected_photos, recover_cover
from app.services.photo.gallery import (
    ReviewedPhotos,
    fill_gallery,
    gallery_candidates,
    review_result,
)
from app.services.photo.inspection import review_images as review_images
from app.services.photo.inspection import review_in_batches as review_in_batches
from app.services.photo.retouch import (
    RetouchFallback,
    needs_text_retouch,
)
from app.services.photo.sample import sample_indexes
from app.services.photo_rules import (
    PhotoReview,
    select_cover,
    select_photo_indexes,
    verified_body_color,
    verified_finish,
    verified_seat_color,
)
from app.services.result_cache import AnalysisCache

log = logging.getLogger("app.services.photo_review")


def _download_photos(urls: list[str]) -> list[bytes | None]:
    """Делит соединения только между снимками одного хоста, сохраняя проверку адреса и TLS.

    :param urls: Адреса ресурсов в порядке обхода.
    :returns: Снимки по позициям или None при ошибке загрузки.
    """
    clients: dict[str, httpx.Client] = {}
    results: list[bytes | None] = []
    with ExitStack() as stack:
        for url in urls:
            try:
                host = urlsplit(url).netloc
            except ValueError:
                results.append(None)
                continue
            if host not in clients:
                clients[host] = stack.enter_context(httpx.Client(trust_env=False))
            results.append(proposal_photo([url], clients[host]))
    return results


async def load_photo_batch(
    urls: list[str],
    seen: set[bytes],
    *,
    originals: bool = False,
) -> list[bytes]:
    """Загружает уникальные снимки в исходном порядке и запоминает их до обработки.

    :param urls: Адреса ресурсов в порядке обхода.
    :param seen: Уже обработанные значения.
    :param originals: Исходные значения до нормализации.
    :returns: Содержимое файлов в порядке обработки.
    """
    batch = []
    unique = list(dict.fromkeys(urls))
    # Две независимые очереди ограничивают память при декодировании больших снимков.
    parts = await asyncio.gather(
        *(asyncio.to_thread(_download_photos, unique[i::2]) for i in range(2)),
    )
    for index, url in enumerate(unique):
        image = parts[index % 2][index // 2]
        if image is None or image in seen:
            continue
        seen.add(image)
        if originals:
            batch.append(image)
            continue
        try:
            image = await asyncio.to_thread(remove_drom_watermark, url, image)
        except (OSError, ValueError, cv2.error):
            log.warning("Unable to remove the Drom overlay before review", exc_info=True)
        batch.append(image)
    return batch


@dataclass
class _ColorSample:
    """Хранит проверенные оригиналы и оставшиеся снимки той же галереи.

    :ivar images: Снимки в порядке обработки.
    :ivar reviews: Результаты проверки снимков.
    :ivar remaining: Оставшиеся снимки.
    """

    images: list[bytes]
    reviews: list[PhotoReview]
    remaining: list[bytes]


def catalog_seats(colors: PhotoColorRequirements, reviews: list[PhotoReview]) -> str | None:
    """Запрещает замену данными опций даже при одном снимке с другим цветом обивки.

    :param colors: Требования к цвету кузова и салона.
    :param reviews: Результаты проверки снимков.
    :returns: Описание сидений, если есть, иначе None.
    """
    if any(
        review.vehicle_photo
        and not review.review_failed
        and review.interior_color
        and review.interior_color != colors.catalog_interior
        for review in reviews
    ):
        return None
    return colors.catalog_interior


async def _check_colors(
    urls: list[str],
    client: ImageReviewer,
    colors: PhotoColorRequirements,
    cache: AnalysisCache | None,
) -> _ColorSample | ReviewedPhotos:
    """Проверяет выбранные ракурсы до подготовки КП, при отказе возвращает причину.

    :param urls: Адреса ресурсов в порядке обхода.
    :param client: Клиент проверки фотографий.
    :param colors: Требования к цвету кузова и салона.
    :param cache: Кэш анализа или None для работы без кэша.
    :returns: Данные для проверки цвета либо проверенные снимки.
    """
    gallery = await load_photo_batch(urls[:30], set())
    indexes = await sample_indexes(gallery, client.run, cache)
    if indexes is None:
        # При недоступной классификации сохраняем последовательный разбор партиями.
        selected, remaining = [], gallery
    else:
        selected = [gallery[i] for i in indexes]
        remaining = [image for i, image in enumerate(gallery) if i not in indexes]
    reviews = await inspection.review_in_batches(selected, client, cache=cache) if selected else []
    while True:
        paint = verified_body_color(reviews) if colors.body.requested else None
        seats = verified_seat_color(reviews) if colors.interior.requested else None
        finishes = colors.body.finishes(paint)
        finish = verified_finish(reviews, paint)
        missing_finish = bool(finishes) and not any(item.matches(finish) for item in finishes)
        interior = seats or catalog_seats(colors, reviews)
        if colors.body.accepts(paint) and colors.interior.accepts(interior) and not missing_finish:
            return _ColorSample(selected, reviews, remaining)
        if (
            indexes is not None
            or not remaining
            or (paint is not None and not colors.body.accepts(paint))
            or (seats is not None and not colors.interior.accepts(seats))
            or (missing_finish and all(item.conflicts(finish) for item in finishes))
        ):
            return ReviewedPhotos(
                [],
                verified_body_color=paint,
                verified_interior_color=seats,
                finish=finish,
            )
        batch, remaining = remaining[:6], remaining[6:]
        selected.extend(batch)
        reviews.extend(await inspection.review_in_batches(batch, client, cache=cache))


async def _extend_sample(
    urls: list[str],
    sample: _ColorSample,
    client: ImageReviewer,
    cache: AnalysisCache | None,
    seen: set[bytes],
    offset: int,
    limit: int,
    use_sample: bool,
) -> None:
    """Добавляет до шести исходников и их оценок в одном порядке.

    :param urls: Адреса ресурсов в порядке обхода.
    :param sample: Выборка снимков.
    :param client: Клиент проверки фотографий.
    :param cache: Кэш анализа или None для работы без кэша.
    :param seen: Уже обработанные значения.
    :param offset: Смещение от начала выборки.
    :param limit: Максимальное число элементов.
    :param use_sample: Использовать ли образец.
    """
    started = monotonic()
    batch = (
        sample.remaining[offset : offset + 6]
        if use_sample
        else await load_photo_batch(urls[offset : min(offset + 6, limit)], seen)
    )
    downloaded = monotonic()
    if batch:
        sample.images.extend(batch)
        sample.reviews.extend(await inspection.review_in_batches(batch, client, cache=cache))
    log.info(
        "Партия фото offset=%s count=%s download_seconds=%.1f review_seconds=%.1f",
        offset, len(batch), downloaded - started, monotonic() - downloaded,
    )


async def _prepare_gallery(
    urls: list[str],
    sample: _ColorSample,
    client: ImageReviewer,
    cover_cache: CoverCache | None,
    cache: AnalysisCache | None,
    prioritize_cover: bool,
    colors: PhotoColorRequirements,
) -> tuple[list[int | None], dict[int, bytes | None]]:
    """Проверяет запасные ракурсы до заполнения галереи и восстановления обложки.

    :param urls: Адреса ресурсов в порядке обхода.
    :param sample: Выборка снимков.
    :param client: Клиент проверки фотографий.
    :param cover_cache: Кэш проверенных обложек.
    :param cache: Кэш анализа или None для работы без кэша.
    :param prioritize_cover: Выбирать ли обложку в первую очередь.
    :param colors: Требования к цвету кузова и салона.
    :returns: Позиции галереи и обработанные снимки по индексам.
    """
    images, reviews = sample.images, sample.reviews
    seen: set[bytes] = set()
    processed: dict[int, bytes | None] = {}
    watermark_backups: dict[int, bytes] = {}
    final_reviews: dict[int, PhotoReview] = {}
    fallback = RetouchFallback(
        client if isinstance(client, ImageEditor) else None,
        cover_cache=cover_cache,
        cache=cache,
    )
    limit = len(sample.remaining) if colors.requested else min(len(urls), 30)
    offset = 0
    while True:
        safe_indexes, enough_photos = gallery_candidates(reviews, processed)
        early_cover = (
            select_cover(safe_indexes, reviews)
            if prioritize_cover and not colors.requested and not fallback.cover_ready else None
        )
        if early_cover is not None and early_cover in processed:
            early_cover = None
        if offset < limit and not enough_photos and early_cover is None:
            await _extend_sample(
                urls, sample, client, cache, seen, offset, limit, colors.requested,
            )
            offset += 6
            continue
        if prioritize_cover:
            # При равном ракурсе предпочитаем снимок без надписей или уже очищенный.
            safe_indexes.sort(key=lambda i: i not in processed and needs_text_retouch(reviews[i]))
        chosen = select_photo_indexes(safe_indexes, reviews)
        if cover_cache and chosen and chosen[0] == 0 and 0 not in processed:
            cached = await cover_cache.get(images[0])
            if cached is not None:
                processed[0] = cached
                fallback.cover_ready = True
                log.info("Использована проверенная обложка для того же первого снимка")
                continue
        pending = [i for i in chosen if i is not None and i not in processed]
        if early_cover is not None and pending and chosen[0] in pending:
            pending = pending[:1]
        if not pending:
            break
        batch_result = await process_selected_photos(pending, images, reviews, client, fallback)
        processed.update(batch_result.images)
        watermark_backups.update(batch_result.watermark_backups)
        final_reviews.update(batch_result.final_reviews)
        for index, final_review in batch_result.final_reviews.items():
            if final_review.body_closed is False:
                reviews[index] = replace(reviews[index], body_closed=False)

    if not chosen or chosen[0] is None:
        cover = await recover_cover(
            chosen,
            images,
            reviews,
            ProcessedPhotos(processed, watermark_backups, final_reviews),
            client,
            fallback,
        )
        if cover is not None:
            chosen = [cover, *(i for i in chosen[1:] if i != cover)]
    fill_gallery(chosen, processed, watermark_backups)
    return chosen, processed


async def prepare_reviewed_photos(
    urls: list[str],
    client: ImageReviewer,
    cover_cache: CoverCache | None = None,
    *,
    cache: AnalysisCache | None = None,
    prioritize_cover: bool = False,
    colors: PhotoColorRequirements = PhotoColorRequirements(),
) -> ReviewedPhotos:
    """Проверяет цвета до ретуши и отбирает до шести ракурсов для КП.

    :param urls: Адреса ресурсов в порядке обхода.
    :param client: Клиент проверки фотографий.
    :param cover_cache: Кэш проверенных обложек.
    :param cache: Кэш анализа или None для работы без кэша.
    :param prioritize_cover: Выбирать ли обложку в первую очередь.
    :param colors: Требования к цвету кузова и салона.
    :returns: Снимки с результатами проверки.
    """
    sample = _ColorSample([], [], [])
    if colors.requested:
        checked = await _check_colors(urls, client, colors, cache)
        if isinstance(checked, ReviewedPhotos):
            return checked
        sample = checked
    reviews = sample.reviews
    paint = verified_body_color(reviews) if colors.body.requested else None
    seats = verified_seat_color(reviews) if colors.interior.requested else None
    finish = verified_finish(reviews, paint)
    chosen, processed = await _prepare_gallery(
        urls, sample, client, cover_cache, cache, prioritize_cover, colors,
    )
    result = review_result(len(urls), reviews, chosen, processed, paint, seats, finish)
    if not seats and colors.catalog_interior:
        result.catalog_interior_color = catalog_seats(colors, reviews)
    return result
