"""Дополнительная выдача с проверкой цвета салона."""

import logging

from app.domain.photo_colors import photo_color_requirements
from app.domain.schemas import CarSearchFilters
from app.offers.contracts import ReportStage
from app.offers.search.contracts import SearchResult
from app.providers.base import (
    ProviderUnavailable,
    SupplementalSearchProvider,
)
from app.services.marketplace_search import (
    exception_types,
    marketplace_filters,
    provider_failure_reason,
)
from app.services.offer_diagnostics import OfferDiagnostics
from app.services.offer_progress import OfferStage

log = logging.getLogger("app.services.offer_workflow")


async def supplemental_search(
    results: dict[str, SearchResult],
    attempt: CarSearchFilters,
    *,
    report_stage: ReportStage,
    diagnostics: OfferDiagnostics,
) -> dict[str, SearchResult]:
    """Догружает объявления при запросе салона и сохраняет диагностику площадки."""
    if "codex" not in results or not photo_color_requirements(attempt).interior.requested:
        return {}
    provider, _ = results["codex"]
    if not isinstance(provider, SupplementalSearchProvider):
        return {}
    await report_stage(OfferStage.SEARCHING)
    try:
        new_listings = await provider.search_additional(marketplace_filters(attempt))
    except ProviderUnavailable as error:
        diagnostics.record_failure("codex", provider_failure_reason(error))
        await report_stage(OfferStage.SEARCHING)
        log.warning("Offer supplemental search unavailable: %s", exception_types(error))
        return {}
    diagnostics.record_listings("codex", new_listings)
    await report_stage(OfferStage.SEARCHING)
    return {"codex": (provider, new_listings)} if new_listings else {}
