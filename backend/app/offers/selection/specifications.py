"""Проверка характеристик и состояния автомобиля."""

import re
from collections.abc import Iterator

from app.domain.fuel import matches_fuel
from app.domain.photo_colors import base_body_colors
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.taxonomy import matches_transmission
from app.domain.vehicle_request import engine_volume


def _normalize_drive(value: str) -> str:
    """Приводит название привода к общему значению.

    :param value: Исходное значение для проверки.
    :returns: Обозначение привода для сравнения.
    """
    value = value.casefold().strip().replace("ё", "е")
    aliases = {
        "полный": "full",
        "полный привод": "full",
        "4wd": "full",
        "awd": "full",
        "передний": "front",
        "передний привод": "front",
        "fwd": "front",
        "задний": "rear",
        "задний привод": "rear",
        "rwd": "rear",
    }
    return aliases.get(value, value)


def specification_rejections(listing: CarListing, filters: CarSearchFilters) -> Iterator[str]:
    """Проверяет двигатель, коробку, привод, кузов и ограничения пробега.

    :param listing: Карточка объявления.
    :param filters: Условия поиска автомобиля.
    :yields: Причины отклонения объявления.
    """
    yield from _engine_rejections(listing, filters)
    yield from _body_rejections(listing, filters)
    if (
        filters.max_mileage_km is not None
        and listing.mileage_km is not None
        and listing.mileage_km > filters.max_mileage_km
    ):
        yield "max_mileage_km"


def _engine_rejections(listing: CarListing, filters: CarSearchFilters) -> Iterator[str]:
    """Проверяет двигатель, топливо, коробку и мощность.

    :param listing: Карточка объявления.
    :param filters: Условия поиска автомобиля.
    :yields: Причины отклонения объявления.
    """
    if bounds := filters.nominal_displacement_bounds:
        volume = engine_volume(listing)
        if volume is None or not bounds[0] <= volume <= bounds[1]:
            yield "nominal_engine_volume_cm3"
    if filters.engine_volume_cm3 is not None:
        volume = engine_volume(listing)
        tolerance = 50 if filters.engine_volume_cm3 % 100 == 0 else 0
        if (
            volume is None
            or volume < filters.engine_volume_cm3 - tolerance
            or (
                filters.trim_level == "maximum"
                and volume > filters.engine_volume_cm3 + tolerance
                and not re.search(
                    r"\b(?:от|не менее|минимум)\s*(?:\d(?:[.,]\d+)?\s*л\b|\d{3,5}\s*см)",
                    filters.search_request,
                    re.I,
                )
            )
        ):
            yield "engine_volume_cm3"
    if not matches_fuel(listing, filters):
        yield "fuel_type"
    if filters.transmission and not matches_transmission(
        filters.transmission, listing.transmission
    ):
        yield "transmission"
    if filters.power_hp is not None and (
        listing.power_hp is None or listing.power_hp < filters.power_hp
    ):
        yield "power_hp"


def _body_rejections(listing: CarListing, filters: CarSearchFilters) -> Iterator[str]:
    """Проверяет цвет, привод, тип кузова и расположение руля.

    :param listing: Карточка объявления.
    :param filters: Условия поиска автомобиля.
    :yields: Причины отклонения объявления.
    """
    if (
        filters.color
        and not set(base_body_colors(listing.color)).intersection(base_body_colors(filters.color))
        and (listing.color is not None or not listing.photos)
    ):
        yield "color"
    if filters.drive:
        attrs = listing.extra.get("attributes")
        actual_drive = str(attrs.get("Привод", "")) if isinstance(attrs, dict) else ""
        if not actual_drive or _normalize_drive(actual_drive) != _normalize_drive(filters.drive):
            yield "drive"
    attrs = listing.extra.get("attributes")
    attrs = attrs if isinstance(attrs, dict) else {}
    if filters.body_type:
        actual = (
            str(attrs.get("Кузов") or attrs.get("Тип кузова") or "").casefold().replace("ё", "е")
        )
        wanted = filters.body_type.casefold().replace("ё", "е")
        if not actual or wanted not in actual:
            yield "body_type"
    if filters.steering_wheel:
        aliases = {"left": "лев", "левый": "лев", "right": "прав", "правый": "прав"}
        wanted = aliases.get(filters.steering_wheel.casefold(), filters.steering_wheel.casefold())
        actual = str(attrs.get("Руль", "")).casefold()
        if not actual or wanted not in actual:
            yield "steering_wheel"
