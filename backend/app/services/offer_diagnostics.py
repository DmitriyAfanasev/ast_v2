"""Сводка решений по объявлениям для сотрудника, обрабатывающего заявку."""

from dataclasses import dataclass, field

from app.domain.errors import InvalidListing
from app.domain.schemas import CarListing
from app.domain.urls import validate_public_url

_SOURCES = {"auto_ru": "Авто.ру", "drom": "Дром"}
_LISTING_HOSTS = {"auto.ru", "auto.drom.ru"}
_COLORS = {"black": "чёрный", "red": "красный", "grey": "серый", "beige": "бежевый",
           "brown": "коричневый", "white": "белый", "blue": "синий", "green": "зелёный",
           "silver": "серебристый", "yellow": "жёлтый", "orange": "оранжевый"}
_CRITERIA = {
    "brand": "другая марка",
    "model": "другая модель или не подтверждено поколение",
    "restyling": "не подтверждён запрошенный рестайлинг",
    "modification": "не подтверждена нужная модификация",
    "trim": "не подтверждена нужная комплектация",
    "city": "другой город или город не указан",
    "year_from": "год ниже требуемого или не указан",
    "year_to": "год выше требуемого или не указан",
    "engine_volume_cm3": "не подходит объём двигателя",
    "fuel_type": "другой тип топлива или тип не указан",
    "transmission": "другая коробка передач или коробка не указана",
    "drive": "другой привод или привод не указан",
    "body_type": "другой кузов или кузов не указан",
    "steering_wheel": "не подходит расположение руля",
    "color": "не подходит цвет кузова",
    "power_hp": "не подходит мощность двигателя",
    "vehicle_condition": "не подходит состояние автомобиля",
    "max_mileage_km": "пробег выше заданного",
}


def describe_filter_rejection(
    reasons: list[str],
    *,
    listing_city: str | None = None,
    requested_city: str | None = None,
) -> str:
    """Переводит коды проверки фильтров в короткие объяснения для админки."""
    messages = []
    for reason in reasons:
        if reason == "demonstration=True":
            messages.append("демонстрационная карточка")
        elif reason.startswith("currency="):
            messages.append("цена указана не в рублях")
        elif reason.startswith("price="):
            messages.append("нет положительной цены")
        elif reason == "city" and requested_city:
            messages.append(
                f"в объявлении указан город «{listing_city}», в заявке «{requested_city}»"
                if listing_city
                else f"в объявлении не указан город (в заявке «{requested_city}»)"
            )
        elif reason in _CRITERIA:
            messages.append(_CRITERIA[reason])
    return "Не соответствует заявке: " + ", ".join(messages) if messages else (
        "Не удалось подтвердить соответствие параметрам заявки."
    )


def describe_interior_rejection(
    reason: str,
    *,
    checked_photos: bool = False,
    photo_color: str | None = None,
) -> str:
    """Различает запрещённый цвет салона и отсутствие подтверждения."""
    if reason == "interior_color_excluded":
        if not checked_photos:
            return "В объявлении указан запрещённый цвет салона."
        color = _COLORS.get(photo_color or "")
        return (
            f"По фотографиям салон запрещённого цвета ({color})."
            if color else "По фотографиям салон запрещённого цвета."
        )
    if checked_photos:
        return "По фотографиям не удалось подтвердить цвет салона."
    return "Цвет салона не подтверждён, снимков для проверки нет."


@dataclass(frozen=True)
class ListingDecision:
    """Хранит видимое обозначение объявления и причину, по которой не подготовлено КП."""

    caption: str
    reason: str | None = None


@dataclass
class OfferDiagnostics:
    """Собирает решения по объявлениям одного поиска без записи в базу."""

    _entries: dict[tuple[str, str], ListingDecision] = field(default_factory=dict)

    def observe(
        self,
        listing: CarListing,
        *,
        reason: str | None = None,
    ) -> None:
        """Добавляет найденную карточку или сохраняет последнюю причину отказа."""
        key = (listing.source, listing.external_id)
        if reason is None and key in self._entries:
            return
        vehicle = " ".join((listing.title or f"{listing.brand} {listing.model}").split())[:140]
        source = _SOURCES.get(listing.source, listing.source)
        reference = f"№ {listing.external_id}"
        if listing.source_url:
            try:
                reference = validate_public_url(listing.source_url, _LISTING_HOSTS)
            except InvalidListing:
                pass
        caption = f"{vehicle}, {source} {reference}"
        if listing.price > 0 and listing.currency == "RUB":
            price = f"{listing.price:,.0f}".replace(",", " ")
            caption += f", {price} ₽"
        self._entries[key] = ListingDecision(caption, reason)

    def summary(
        self,
        message: str | None = None,
    ) -> str:
        """Формирует текст для истории заявок и различает пустую выборку и отказы."""
        if not self._entries:
            return message or "Поиск завершился, но объявления по заявке не найдены."
        headline = message or "КП не сформировано по результатам поиска."
        lines = [headline, f"Найдено карточек: {len(self._entries)}."]
        lines.extend(
            f"• {entry.caption} — {entry.reason or 'Карточка не дошла до окончательного отбора.'}"
            for entry in self._entries.values()
        )
        return "\n".join(lines)
