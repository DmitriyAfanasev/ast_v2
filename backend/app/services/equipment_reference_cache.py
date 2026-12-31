"""Постоянный запасной источник оснащения из уже проверенных карточек."""

import json

from pydantic import BaseModel, ConfigDict, Field

from app.domain.schemas import CarListing
from app.offers.equipment import MIN_PROPOSAL_FEATURES, catalog_features, equipment_identity
from app.quotes.ports import Cache
from app.services.result_cache import read_result, result_key, save_result


class EquipmentReference(BaseModel):
    """Хранит оснащение и ссылку на объявление точно названной версии.

    :cvar model_config: Параметры проверки и сериализации модели.
    :ivar source_url: Ссылка на исходное объявление.
    :ivar features: Опции для печати в КП.
    """

    model_config = ConfigDict(extra="forbid")
    source_url: str = Field(min_length=1)
    features: list[str] = Field(min_length=MIN_PROPOSAL_FEATURES)


def equipment_reference_key(listing: CarListing) -> str | None:
    """Создаёт ключ только при известной версии, годе и параметрах двигателя.

    :param listing: Карточка объявления.
    :returns: Ключ эталона оснащения, если есть, иначе None.
    """
    identity = equipment_identity(listing)
    if identity is None:
        return None
    return result_key("equipment-catalog-v3", json.dumps(identity, ensure_ascii=False))


async def save_equipment_reference(cache: Cache | None, listing: CarListing) -> None:
    """Сохраняет на час только достаточно подробную проверенную карточку.

    :param cache: Кэш повторно используемых результатов.
    :param listing: Карточка объявления.
    """
    key = equipment_reference_key(listing)
    features = catalog_features(listing)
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
            features=features,
        ),
    )


async def read_equipment_reference(
    cache: Cache | None,
    listing: CarListing,
) -> EquipmentReference | None:
    """Читает сохранённое оснащение только для совпавшей версии автомобиля.

    :param cache: Кэш повторно используемых результатов.
    :param listing: Карточка объявления.
    :returns: Справочные данные об оснащении, если есть, иначе None.
    """
    key = equipment_reference_key(listing)
    return await read_result(cache, key, EquipmentReference) if key else None
