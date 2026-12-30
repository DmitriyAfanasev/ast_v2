"""Проверка фотографии и формирование PDF выбранного кандидата."""

import asyncio
import logging
from decimal import Decimal
from typing import Protocol

from app.documents.offer import display_vehicle
from app.domain.photo_colors import PaintFinish, PhotoColorRequirements, photo_color_requirements
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.seller_type import SellerType, seller_type
from app.offers.contracts import (
    CandidatePhotoRejection,
    PreparedOffer,
    ReportStage,
)
from app.offers.models import OfferCandidate
from app.offers.ports import OfferRenderer
from app.services.offer_diagnostics import (
    OfferDiagnostics,
    describe_photo_color_rejection,
)
from app.services.offer_progress import OfferStage
from app.services.photo_review import ReviewedPhotos

log = logging.getLogger("app.services.offer_workflow")


class CandidatePhotos(Protocol):
    """Проверяет галерею кандидата перед печатью."""

    async def get(self, listing: CarListing) -> ReviewedPhotos:
        """Возвращает снимки с результатами проверки цветов."""
        ...


def _color_rejection(
    chosen: OfferCandidate,
    colors: PhotoColorRequirements,
    selected_photos: list[bytes | None],
) -> str | None:
    """Сверяет проверенные цвета, учитывая подтверждённую обивку из каталога."""
    body = (
        selected_photos.verified_body_color if isinstance(selected_photos, ReviewedPhotos) else None
    )
    interior = (
        selected_photos.verified_interior_color
        if isinstance(selected_photos, ReviewedPhotos)
        else None
    )
    finish = (
        selected_photos.finish if isinstance(selected_photos, ReviewedPhotos) else PaintFinish()
    )
    if isinstance(selected_photos, ReviewedPhotos) and selected_photos.catalog_interior_color:
        interior = colors.for_listing(chosen.listing).catalog_interior
        log.info(
            "Цвет салона по опциям source=%s id=%s interior=%s",
            chosen.listing.source,
            chosen.listing.external_id,
            interior,
        )
    reason = describe_photo_color_rejection(colors, body, interior, finish)
    log.info(
        "Offer photo colors source=%s id=%s body=%s interior=%s finish=%s accepted=%s",
        chosen.listing.source,
        chosen.listing.external_id,
        body,
        interior,
        finish,
        reason is None,
    )
    return reason


async def render_candidate(
    chosen: OfferCandidate,
    total: Decimal,
    filters: CarSearchFilters,
    report_stage: ReportStage,
    diagnostics: OfferDiagnostics,
    photos: CandidatePhotos,
    render: OfferRenderer,
) -> PreparedOffer | CandidatePhotoRejection:
    """Проверяет пожелания по цветам и обложку по фотографиям до формирования PDF."""
    await report_stage(OfferStage.PREPARING_PHOTOS)
    colors = photo_color_requirements(filters)
    for attempt in range(2):
        try:
            selected_photos = await photos.get(chosen.listing)
            break
        except (TimeoutError, OSError, ValueError, RuntimeError) as exc:
            log.warning(
                "Ошибка галереи id=%s attempt=%s error=%s",
                chosen.listing.external_id,
                attempt + 1,
                type(exc).__name__,
            )
    else:
        diagnostics.observe(chosen.listing, reason="Две попытки проверки фото не удались.")
        return CandidatePhotoRejection.COVER
    if colors.requested and (reason := _color_rejection(chosen, colors, selected_photos)):
        diagnostics.observe(chosen.listing, reason=reason)
        return CandidatePhotoRejection.COLOR
    log.info(
        "Offer proposal photos: source=%s available=%s of %s",
        chosen.listing.source,
        sum(photo is not None for photo in selected_photos),
        len(selected_photos),
    )
    if not selected_photos or not selected_photos[0]:
        diagnostics.observe(chosen.listing, reason="Нет проверенного основного фото для КП.")
        photo_diagnostics = (
            selected_photos.diagnostics if isinstance(selected_photos, ReviewedPhotos) else {}
        )
        log.warning(
            "Offer candidate source=%s id=%s url=%s rejected: "
            "no verified front photo; photo_diagnostics=%s",
            chosen.listing.source,
            chosen.listing.external_id,
            chosen.listing.source_url,
            photo_diagnostics,
        )
        return CandidatePhotoRejection.COVER
    await report_stage(OfferStage.CREATING_PDF)
    try:
        pdf = await asyncio.to_thread(render, chosen, total, selected_photos)
        if not pdf:
            raise ValueError("Пустой PDF")
    except (OSError, ValueError, RuntimeError):
        log.exception("Не удалось сформировать PDF id=%s", chosen.listing.external_id)
        diagnostics.observe(chosen.listing, reason="Не удалось сформировать PDF для карточки.")
        return CandidatePhotoRejection.PDF
    vehicle = display_vehicle(chosen.listing)
    name = f"{vehicle.make} {vehicle.model}"
    return PreparedOffer(
        pdf=pdf,
        listing_url=chosen.listing.source_url or None,
        vehicle=f"{name}, {vehicle.year}" if vehicle.year else name,
        price_rub=total,
        listing_price_rub=chosen.listing.price,
        listing_city=chosen.listing.city,
        seller_type=seller_type(chosen.listing) or SellerType.UNKNOWN,
    )
