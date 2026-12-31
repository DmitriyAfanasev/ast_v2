"""Отбор кандидатов по подтверждённым характеристикам."""

import logging
from collections.abc import Sequence
from decimal import Decimal

from app.domain.markup import Markup
from app.domain.offer_calculation import exceeds_offer_limit
from app.domain.schemas import CarListing, CarSearchFilters
from app.offers.cards.rules import excluded_location, rejection_reasons, verified_candidate
from app.offers.diagnostics.report import (
    OfferDiagnostics,
    describe_filter_rejection,
    describe_interior_rejection,
)
from app.offers.models import OfferCandidate
from app.offers.selection.eligibility import matches_required_evidence
from app.offers.selection.pricing import final_price

log = logging.getLogger("app.services.offer_cards")


FILTER_CRITERIA = (
    "brand",
    "model",
    "generation_code",
    "restyling",
    "modification",
    "trim",
    "city",
    "year_from",
    "year_to",
    "model_year",
    "engine_volume_cm3",
    "nominal_engine_volume_cm3",
    "fuel_type",
    "transmission",
    "drive",
    "body_type",
    "steering_wheel",
    "color",
    "power_hp",
    "vehicle_condition",
    "max_mileage_km",
)


def eligible_candidates(
    details: Sequence[CarListing],
    filters: CarSearchFilters,
    vat: Decimal,
    markup: Markup,
    diagnostics: OfferDiagnostics,
    checked: Sequence[list[str]] | None = None,
) -> list[OfferCandidate]:
    """Проверяет требования к машине, сохраняя запасные варианты сверх бюджета.

    :param details: Подробные сведения об объявлениях.
    :param filters: Условия поиска автомобиля.
    :param vat: Ставка НДС в долях единицы.
    :param markup: Правило расчёта наценки.
    :param diagnostics: Накопленные результаты и причины отсева.
    :param checked: Проверенные варианты.
    :returns: Кандидаты, прошедшие отбор.
    """
    candidates = []
    rejected = dict.fromkeys(FILTER_CRITERIA, 0)
    if checked is None:
        checked = [rejection_reasons(listing, filters) for listing in details]
    for listing, reasons in zip(details, checked, strict=True):
        if excluded_location(listing):
            diagnostics.observe(listing, reason="Местоположение исключено из подбора.")
            continue
        if reasons:
            diagnostics.observe(
                listing,
                reason=describe_filter_rejection(
                    reasons,
                    listing_city=listing.city,
                    requested_city=filters.city,
                ),
            )
            for reason in reasons:
                if reason in rejected:
                    rejected[reason] += 1
            log.info(
                "Offer candidate source=%s id=%s url=%s rejected: %s",
                listing.source,
                listing.external_id,
                listing.source_url,
                reasons,
            )
            continue
        item = verified_candidate(listing, filters)
        listing = item.listing
        evidence_failure = matches_required_evidence(listing, filters)
        if evidence_failure == "interior_color_unconfirmed" and listing.photos:
            log.info(
                "Offer candidate source=%s id=%s: checking interior from photos",
                listing.source,
                listing.external_id,
            )
        elif evidence_failure:
            diagnostics.observe(listing, reason=describe_interior_rejection(evidence_failure))
            attributes = listing.extra.get("attributes")
            attrs = attributes if isinstance(attributes, dict) else {}
            log.info(
                "Offer candidate source=%s id=%s rejected: %s "
                "description_present=%s vat_mentioned=%s vat_badge_present=%s interior_present=%s",
                listing.source,
                listing.external_id,
                evidence_failure,
                bool(listing.description_original.strip()),
                "ндс" in listing.description_original.casefold(),
                any("ндс" in str(key).casefold() for key in attrs),
                bool(attrs.get("Цвет салона")),
            )
            continue
        total = final_price(item, vat, markup)
        diagnostics.record_price(listing, total)
        within_budget = filters.budget_rub is None or total <= filters.budget_rub
        log.info(
            "Offer candidate source=%s id=%s url=%s score=%s price=%s "
            "vat=%s final_price=%s within_budget=%s",
            listing.source,
            listing.external_id,
            listing.source_url,
            item.score,
            listing.price,
            item.vat,
            total,
            within_budget,
        )
        if exceeds_offer_limit(total, filters.budget_rub):
            diagnostics.observe(
                listing,
                reason="Итоговая цена с НДС и наценкой выше бюджета на 15% или более.",
            )
            continue
        candidates.append(item)
    log.info("Offer rejection counts by criterion: %s", rejected)
    return candidates
