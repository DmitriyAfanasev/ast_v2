"""Восстановление опций своей карточки и отдельный подбор оснащения по аналогу."""

from app.documents.offer import display_trim, proposal_features
from app.llm.equipment import clean_equipment
from app.ready.models import MAX_CARD_OPTIONS, Card, key
from app.ready.selection import Pick
from app.services.equipment_enrichment import MIN_PROPOSAL_FEATURES, matching_equipment_listing


def retain_equipment(previous: Card | None, fresh: Card) -> Card:
    """Восполняет только оснащение при повторном открытии той же машины у того же продавца."""
    if not previous or previous.status != "active" or fresh.status != "active":
        return fresh
    if (
        previous.external_id != fresh.external_id
        or previous.url != fresh.url
        or previous.observed >= fresh.observed
        or previous.family != fresh.family
        or not fresh.seller
        or previous.seller != fresh.seller
        or not fresh.year
        or previous.year != fresh.year
        or previous.vin != fresh.vin
        or previous.vehicle_key != fresh.vehicle_key
        or (previous.trim and fresh.trim and key(previous.trim) != key(fresh.trim))
    ):
        return fresh
    for field in (
        "generation",
        "generation_number",
        "modification",
        "restyling",
        "engine_volume_cm3",
        "power_hp",
        "drive",
        "transmission",
        "fuel_type",
        "body_type",
    ):
        old, new = getattr(previous, field), getattr(fresh, field)
        if old is not None and new is not None and old != new:
            return fresh
    options = list(dict.fromkeys([*fresh.equipment, *previous.equipment]))[:MAX_CARD_OPTIONS]
    return fresh.model_copy(update={"equipment": options, "trim": fresh.trim or previous.trim})


def same_version(target: Card, other: Card) -> bool:
    """Требует явную комплектацию, год и двигатель, исключает несовместимые версии."""
    if not display_trim(target.trim) or key(target.trim or "") != key(other.trim or ""):
        return False
    if not target.engine_volume_cm3 or not target.power_hp or not target.fuel_type:
        return False
    return all(
        getattr(target, field) == getattr(other, field)
        for field in (
            "generation",
            "generation_number",
            "restyling",
            "modification",
            "model_year",
            "transmission",
            "drive",
            "body_type",
            "steering_wheel",
        )
    )


def supplement_equipment(target: Pick, candidates: list[Pick]) -> bool:
    """Добавляет опции одного проверенного аналога со ссылкой, исключая цепочки переноса."""
    listing = target.candidate.listing
    if len(proposal_features(listing)) >= MIN_PROPOSAL_FEATURES:
        return True
    for other in candidates:
        reference = other.candidate.listing
        if (
            not reference.source_url
            or reference.source_url == listing.source_url
            or reference.extra.get("borrowed_equipment_source")
            or not same_version(target.card, other.card)
            or not matching_equipment_listing(listing, reference)
        ):
            continue
        options = [item.removesuffix(" (по каталогу)") for item in proposal_features(reference)]
        combined = clean_equipment([*listing.equipment, *options])
        if (
            len(proposal_features(listing.model_copy(update={"equipment": combined})))
            < MIN_PROPOSAL_FEATURES
        ):
            continue
        listing.equipment = combined
        listing.extra["borrowed_equipment_source"] = reference.source_url
        return True
    return False
