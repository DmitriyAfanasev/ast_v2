"""Выбор безопасных кадров и сборка результата проверки галереи."""

import logging

from app.domain.photo_colors import PaintFinish
from app.domain.reviewed_photos import ReviewedPhotos as ReviewedPhotos
from app.services.photo_rules import PhotoReview, consensus_color, select_cover

log = logging.getLogger(__name__)


def gallery_candidates(
    reviews: list[PhotoReview],
    processed: dict[int, bytes | None],
) -> tuple[list[int], bool]:
    """Возвращает безопасные кадры и признак достаточности ракурсов.

    :param reviews: Результаты проверки снимков.
    :param processed: Уже обработанные элементы.
    :returns: Индексы кандидатов и признак дополнительной проверки.
    """
    safe_indexes = [
        i
        for i, review in enumerate(reviews)
        if review.vehicle_photo
        and not (review.review_failed or review.uncertain)
        and (i not in processed or processed[i] is not None)
    ]
    safe = [reviews[i] for i in safe_indexes]
    found = {r.view for r in safe if r.view_certain}
    enough_photos = (
        len(safe) >= 6
        and select_cover(safe_indexes, reviews) is not None
        and (not any(r.categorized for r in safe) or {"dashboard", "rear_seats", "door"} <= found)
    )
    return safe_indexes, enough_photos


def fill_gallery(
    chosen: list[int | None],
    processed: dict[int, bytes | None],
    watermark_backups: dict[int, bytes],
) -> None:
    """Заполняет пропуски проверенными снимками со знаком Дрома при наличии обложки.

    :param chosen: Выбранный кандидат.
    :param processed: Уже обработанные элементы.
    :param watermark_backups: Резервные снимки с водяным знаком.
    """
    if chosen and chosen[0] is not None:
        # Резервные снимки прошли проверку номеров и содержат только знак площадки.
        for index in sorted(watermark_backups):
            if index in chosen:
                continue
            try:
                slot = chosen.index(None, 1)
                chosen[slot] = index
            except ValueError:
                if len(chosen) >= 6:
                    break
                chosen.append(index)
            processed[index] = watermark_backups[index]
            log.info("Using photo %s with only the Drom watermark in the gallery", index)


def review_result(
    url_count: int,
    reviews: list[PhotoReview],
    chosen: list[int | None],
    processed: dict[int, bytes | None],
    paint: str | None,
    seats: str | None,
    finish: PaintFinish,
) -> ReviewedPhotos:
    """Собирает снимки, подтверждённые цвета и результаты проверки галереи.

    :param url_count: Число ссылок.
    :param reviews: Результаты проверки снимков.
    :param chosen: Выбранный кандидат.
    :param processed: Уже обработанные элементы.
    :param paint: Окраска кузова.
    :param seats: Данные об обивке сидений.
    :param finish: Характер покрытия кузова.
    :returns: Снимки с результатами проверки.
    """
    log.info(
        "Photo review: listing_urls=%s downloaded_unique=%s review_failed=%s "
        "plate_uncertain=%s text_unsafe=%s selected_after_final_check=%s cover_index=%s",
        min(url_count, 30),
        len(reviews),
        sum(review.review_failed for review in reviews),
        sum(not review.review_failed and review.uncertain for review in reviews),
        sum(review.text_unsafe is True for review in reviews),
        sum(i is not None for i in chosen),
        chosen[0] if chosen else None,
    )
    if any(review.uncertain for review in reviews):
        log.warning("Some photo regions were not confidently identified")
    selected_images = [processed[i] if i is not None else None for i in chosen]
    if not chosen and processed:
        selected_images = [None]
    return ReviewedPhotos(
        selected_images,
        body_color=paint or consensus_color(r.body_color for r in reviews if r.vehicle_photo),
        verified_body_color=paint,
        finish=finish,
        interior_color=seats
        or consensus_color(r.interior_color for r in reviews if r.vehicle_photo),
        verified_interior_color=seats,
        diagnostics={
            "photo_urls": url_count,
            "downloaded_unique": len(reviews),
            "review_failed": sum(review.review_failed for review in reviews),
            "plate_uncertain": sum(
                not review.review_failed and review.uncertain for review in reviews
            ),
            "text_unsafe": sum(review.text_unsafe is True for review in reviews),
            "final_check_rejected": sum(image is None for image in processed.values()),
            "confirmed_cover_candidates": sum(
                r.vehicle_photo and select_cover([i], reviews) is not None
                for i, r in enumerate(reviews)
            ),
        },
    )
