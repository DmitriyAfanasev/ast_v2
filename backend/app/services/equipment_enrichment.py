"""Проверка сопоставимости объявлений для восполнения оснащения КП."""

from app.documents.offer import display_trim, proposal_features
from app.domain.schemas import CarListing
from app.domain.taxonomy import matches_model_name

MIN_PROPOSAL_FEATURES = 4


def matching_equipment_listing(target: CarListing, candidate: CarListing) -> bool:
    """Допускает перенос списка только с той же версии, года и двигателя."""
    target_trim = display_trim(target.extra.get("equipment_display"))
    candidate_trim = display_trim(candidate.extra.get("equipment_display"))
    if not target_trim or not candidate_trim or target_trim.casefold() != candidate_trim.casefold():
        return False
    if target.year is None or candidate.year != target.year:
        return False
    if target.brand.casefold() != candidate.brand.casefold() or not matches_model_name(
        target.brand, target.model, candidate.model, candidate.title
    ):
        return False
    if target.external_id == candidate.external_id and target.source == candidate.source:
        return False
    for field in ("engine_volume_cm3", "power_hp", "fuel_type"):
        wanted = getattr(target, field)
        actual = getattr(candidate, field)
        if wanted is not None and (actual is None or wanted != actual):
            return False
    return len(proposal_features(candidate)) >= MIN_PROPOSAL_FEATURES
