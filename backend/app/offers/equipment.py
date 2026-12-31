"""Проверка сопоставимости объявлений для восполнения оснащения КП."""

from typing import NamedTuple

from app.domain.schemas import CarListing
from app.domain.taxonomy import matches_model_name
from app.offers.vehicle import display_trim, proposal_features

MIN_PROPOSAL_FEATURES = 4


class EquipmentIdentity(NamedTuple):
    """Идентифицирует версию для общего кэша почтовых и прямых КП в порядке полей v3.

    :ivar brand: Марка автомобиля.
    :ivar model: Модель автомобиля.
    :ivar year: Год выпуска автомобиля.
    :ivar trim: Название комплектации.
    :ivar volume_cm3: Объём двигателя в кубических сантиметрах.
    :ivar power_hp: Мощность двигателя в лошадиных силах.
    :ivar fuel: Вид топлива.
    """

    brand: str
    model: str
    year: int
    trim: str
    volume_cm3: int
    power_hp: str
    fuel: str


def equipment_identity(listing: CarListing) -> EquipmentIdentity | None:
    """Разрешает поиск и кэширование лишь для известной версии, года и двигателя.

    :param listing: Карточка объявления.
    :returns: Признаки для сверки оснащения, если есть, иначе None.
    """
    trim = display_trim(listing.extra.get("equipment_display"))
    if not (
        trim
        and listing.year
        and listing.engine_volume_cm3
        and listing.power_hp
        and listing.fuel_type
    ):
        return None
    return EquipmentIdentity(
        listing.brand.casefold(),
        listing.model.casefold(),
        listing.year,
        trim.casefold(),
        listing.engine_volume_cm3,
        str(listing.power_hp),
        listing.fuel_type,
    )


def sufficient_equipment(listing: CarListing) -> bool:
    """Не дополняет четыре опции или уже имеющийся непустой каталог.

    :param listing: Карточка объявления.
    :returns: True, если оснащение достаточно подробно.
    """
    return len(proposal_features(listing)) >= MIN_PROPOSAL_FEATURES or bool(
        catalog_features(listing)
    )


def matching_equipment_listing(target: CarListing, candidate: CarListing) -> bool:
    """Допускает перенос списка только с той же версии, года и двигателя.

    :param target: Целевой вариант.
    :param candidate: Кандидат для подготовки КП.
    :returns: True, если карточка подходит для сверки оснащения.
    """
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
    return (
        target.engine_volume_cm3 is not None
        and target.engine_volume_cm3 == candidate.engine_volume_cm3
        and target.power_hp is not None
        and target.power_hp == candidate.power_hp
        and target.fuel_type is not None
        and target.fuel_type == candidate.fuel_type
        and len(catalog_features(candidate)) >= MIN_PROPOSAL_FEATURES
    )


def catalog_features(listing: CarListing) -> list[str]:
    """Выбирает только опции каталога, исключая дополнения конкретного продавца.

    :param listing: Карточка объявления.
    :returns: Оснащение по каталогу.
    """
    return [
        item.removesuffix(" (по каталогу)")
        for item in proposal_features(listing.model_copy(update={"equipment": []}))
    ]
