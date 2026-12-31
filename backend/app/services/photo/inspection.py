"""Проверка снимков моделью и кэширование оценок."""

import asyncio
import logging
from hashlib import sha256

from app.offers.batch_tasks import gather_batch
from app.offers.ports import ImageReviewer
from app.services.photo_rules import (
    PhotoReview,
    parse_review_response,
    review_messages,
)
from app.services.result_cache import RESULT_TTL_SECONDS, AnalysisCache

log = logging.getLogger("app.services.photo_review")


VERIFIED_TTL = 30 * 24 * 60 * 60


async def review_images(
    images: list[bytes],
    client: ImageReviewer,
    *,
    cache: AnalysisCache | None = None,
    already_masked: bool = False,
) -> list[PhotoReview]:
    """Запрашивает у модели разметку фотографий и разбирает её ответ.

    :param images: Снимки в порядке обработки.
    :param client: Клиент проверки фотографий.
    :param cache: Кэш анализа или None для работы без кэша.
    :param already_masked: Скрыты ли номера до проверки.
    :returns: Оценки в порядке фотографий.
    """
    messages = review_messages(len(images), already_masked=already_masked)
    if cache is not None:
        hashes = [sha256(image).hexdigest() for image in images]
        key = cache.key("masked-v1" if already_masked else "gallery-v2", [messages, hashes])
        saved = await cache.storage.get(key)
        if saved:
            try:
                return parse_review_response(saved.decode(), len(images))
            except ValueError:
                log.warning("Повреждён кэш проверки галереи")
    response = await client.run(messages, images)
    reviews = parse_review_response(response, len(images))
    if cache is not None:
        ttl = VERIFIED_TTL if already_masked else RESULT_TTL_SECONDS
        await cache.storage.set(key, response.encode(), ttl)
    return reviews


async def review_in_batches(
    images: list[bytes],
    client: ImageReviewer,
    *,
    cache: AnalysisCache | None = None,
    already_masked: bool = False,
) -> list[PhotoReview]:
    """Ограничивает размер запроса и изолирует ошибку отдельной группы.

    :param images: Снимки в порядке обработки.
    :param client: Клиент проверки фотографий.
    :param cache: Кэш анализа или None для работы без кэша.
    :param already_masked: Скрыты ли номера до проверки.
    :returns: Оценки в порядке фотографий.
    """
    semaphore = asyncio.Semaphore(2)

    async def review(batch: list[bytes]) -> list[PhotoReview]:
        """Проверяет одну партию изображений через модель.

        :param batch: Партия для совместной обработки.
        :returns: Оценки в порядке фотографий.
        """
        try:
            async with semaphore:
                return await review_images(
                    batch,
                    client,
                    already_masked=already_masked,
                    cache=cache,
                )
        except (TimeoutError, ValueError, RuntimeError) as error:
            log.warning(
                "Photo batch could not be reviewed (%s); photos will not be used",
                type(error).__name__,
            )
            return [PhotoReview(False, False, True, [], review_failed=True) for _ in batch]
        except Exception:
            log.warning("Photo batch could not be reviewed; photos will not be used", exc_info=True)
            return [PhotoReview(False, False, True, [], review_failed=True) for _ in batch]

    batches = [images[i : i + 3] for i in range(0, len(images), 3)]
    results = await gather_batch(*(review(batch) for batch in batches))
    return [item for batch in results for item in batch]
