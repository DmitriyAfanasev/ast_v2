"""Постоянный запасной источник оснащения из уже проверенных карточек."""

import json

from pydantic import BaseModel, ConfigDict, Field

from app.documents.offer import display_trim, proposal_features
from app.domain.schemas import CarListing
from app.quotes.ports import Cache
from app.services.equipment_enrichment import MIN_PROPOSAL_FEATURES
from app.services.result_cache import read_result, result_key, save_result


class EquipmentReference(BaseModel):
    """Хранит оснащение и ссылку на объявление точно названной версии."""

    model_config = ConfigDict(extra="forbid")
    source_url: str = Field(min_length=1)
    features: list[str] = Field(min_length=MIN_PROPOSAL_FEATURES)


def equipment_reference_key(listing: CarListing) -> str | None:
    """Создаёт ключ только при известной версии, годе и параметрах двигателя."""
    trim = display_trim(listing.extra.get("equipment_display"))
    if not trim or listing.year is None:
        return None
    identity = (
        listing.brand.casefold(),
        listing.model.casefold(),
        listing.year,
        trim.casefold(),
        listing.engine_volume_cm3,
        str(listing.power_hp) if listing.power_hp is not None else None,
        listing.fuel_type,
    )
    return result_key("equipment-reference-v1", json.dumps(identity, ensure_ascii=False))


async def save_equipment_reference(cache: Cache | None, listing: CarListing) -> None:
    """Сохраняет на семь дней только достаточно подробную проверенную карточку."""
    key = equipment_reference_key(listing)
    features = proposal_features(listing)
    if (
        cache is None
        or key is None
        or not listing.source_url
        or len(features) < MIN_PROPOSAL_FEATURES
    ):
        return
    await save_result(
        cache,
        key,
        EquipmentReference(
            source_url=listing.source_url,
            features=[item.removesuffix(" (по каталогу)") for item in features],
        ),
    )


async def read_equipment_reference(
    cache: Cache | None, listing: CarListing
) -> EquipmentReference | None:
    """Читает сохранённое оснащение только для совпавшей версии автомобиля."""
    key = equipment_reference_key(listing)
    return await read_result(cache, key, EquipmentReference) if key else None
