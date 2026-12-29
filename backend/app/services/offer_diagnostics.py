"""Сводка решений по объявлениям для сотрудника, обрабатывающего заявку."""

import logging
import re
from dataclasses import dataclass, field
from decimal import Decimal

from app.domain.errors import InvalidListing
from app.domain.fuel import fuel_alternatives
from app.domain.mercedes import e_class_search_indexes
from app.domain.photo_colors import (
    COLOR_NAMES,
    PaintFinish,
    PhotoColorRequirements,
    photo_color_requirements,
)
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.urls import validate_public_url
from app.domain.vehicle_request import catalog_model_year
from app.services.offer_progress import ComparedListing, ProviderResults

_SOURCES = {"auto_ru": "Авто.ру", "drom": "Дром", "avito": "Авито", "avtonika": "Авито"}
log = logging.getLogger(__name__)
_LISTING_HOSTS = {"auto.ru", "auto.drom.ru", "www.avito.ru"}
_FUELS = {
    "petrol": "бензин",
    "diesel": "дизель",
    "hybrid": "гибрид",
    "electric": "электро",
    "lpg": "газ",
}
_CRITERIA = {
    "brand": "другая марка",
    "model": "другая модель или не подтверждено поколение",
    "generation_code": "не подтверждён запрошенный индекс поколения",
    "restyling": "не подтверждён запрошенный рестайлинг",
    "modification": "не подтверждена нужная модификация",
    "trim": "не подтверждена нужная комплектация",
    "city": "другой город или город не указан",
    "year_from": "год ниже требуемого или не указан",
    "year_to": "год выше требуемого или не указан",
    "model_year": "не подтверждены запрошенный модельный год или соответствующее поколение",
    "engine_volume_cm3": "не подходит объём двигателя",
    "nominal_engine_volume_cm3": "не подходит объём двигателя",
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
    return (
        "Не соответствует заявке: " + ", ".join(messages)
        if messages
        else ("Не удалось подтвердить соответствие параметрам заявки.")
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
        color = COLOR_NAMES.get(photo_color or "")
        return (
            f"По фотографиям салон запрещённого цвета ({color})."
            if color
            else "По фотографиям салон запрещённого цвета."
        )
    if checked_photos:
        return "По фотографиям не удалось подтвердить цвет салона."
    return "Цвет салона не подтверждён, снимков для проверки нет."


def describe_photo_color_rejection(
    colors: PhotoColorRequirements,
    body: str | None,
    interior: str | None,
    finish: PaintFinish = PaintFinish(),
) -> str | None:
    """Различает несовпадение, прямой запрет и отсутствие подтверждения по снимкам."""
    for part, rule, observed in (
        ("кузова", colors.body, body),
        ("салона", colors.interior, interior),
    ):
        if observed is None or rule.accepts(observed):
            continue
        actual = COLOR_NAMES.get(observed, observed)
        if observed in rule.excluded:
            if part == "салона":
                return describe_interior_rejection(
                    "interior_color_excluded",
                    checked_photos=True,
                    photo_color=observed,
                )
            return f"По фотографиям кузов запрещённого цвета ({actual})."
        wanted = " или ".join(COLOR_NAMES.get(color, color) for color in rule.allowed)
        return f"По фотографиям цвет {part} — {actual}, в заявке — {wanted}."
    if not colors.body.accepts(body):
        return "По фотографиям не удалось подтвердить цвет кузова."
    finishes = colors.body.finishes(body)
    if finishes and not any(item.matches(finish) for item in finishes):
        wanted = " или ".join(item.description() for item in finishes)
        actual = finish.description() or "не подтверждено"
        return f"По фотографиям покрытие кузова — {actual}, в заявке — {wanted}."
    if not colors.interior.accepts(interior):
        return "По фотографиям не удалось подтвердить цвет салона."
    return None


def legacy_review_urls(summary: str) -> list[str]:
    """Читает только ссылки из строк карточек старой сводки, исключая текст отказов."""
    urls = []
    remaining = 0
    for line in summary.splitlines():
        if header := re.fullmatch(r"Найдено карточек: (\d{1,9})\.", line):
            remaining = int(header[1])
        elif remaining and line.startswith("• "):
            remaining -= 1
            match = re.fullmatch(
                r"• .{1,140}, (?:Авто\.ру|Дром|Авито) (https://[^\s,]+)"
                r"(?:, [\d ]+ ₽)? — .+",
                line,
            )
            if match:
                urls.append(match[1])
        else:
            remaining = 0
    return urls


@dataclass(frozen=True)
class ListingDecision:
    """Хранит видимое обозначение объявления и причину, по которой не подготовлено КП."""

    caption: str
    reason: str | None = None
    manual_review: bool = False
    preliminary_match: bool = False
    url: str | None = None
    title: str = ""
    price_rub: str | None = None


@dataclass
class OfferDiagnostics:
    """Собирает решения по объявлениям одного поиска без записи в базу."""

    _entries: dict[tuple[str, str], ListingDecision] = field(default_factory=dict)
    _prices: dict[tuple[str, str], Decimal] = field(default_factory=dict)
    _skipped: dict[tuple[str, str], str] = field(default_factory=dict)
    _search_lines: tuple[str, ...] = ()
    _requested_options: bool = False

    _found: dict[str, set[tuple[str, str]]] = field(default_factory=dict)
    _failures: dict[str, str] = field(default_factory=dict)
    budget_rub: Decimal | None = None

    def record_listings(self, name: str, listings: list[CarListing]) -> None:
        """Объединяет выдачи при расширении поиска до фильтрации и проверки карточек."""
        identifiers = self._found.setdefault(name, set())
        identifiers.update((item.source, item.external_id) for item in listings)

    def record_failure(self, name: str, reason: str) -> None:
        """Запоминает безопасную причину отказа, не обнуляя частичную выдачу."""
        self._failures[name] = reason

    def include_results(self, other: "OfferDiagnostics") -> None:
        """Добавляет выдачу автомобиля к итогам письма без повторного подсчёта объявлений."""
        for name, found in other._found.items():
            self._found.setdefault(name, set()).update(found)
        self._failures.update(other._failures)

    def search_results(self) -> ProviderResults:
        """Отличает пустую выдачу от сбоя без единого успешного поиска."""
        return {
            name: {
                "count": len(self._found[name]) if name in self._found else None,
                "failure": self._failures.get(name),
            }
            for name in sorted(self._found.keys() | self._failures.keys())
        }

    def record_search(self, filters: CarSearchFilters) -> None:
        """Сохраняет исходные условия и краткую историю расширения поиска."""
        query = " ".join(part for part in (filters.brand, filters.model) if part)
        regions = filters.city or "все регионы России"
        lines = [
            f"Поиск по запросу «{query}»" if query else "Параметры поиска",
            "• Раздел площадок — «Все»",
            f"• География — {regions}",
        ]
        indexes = e_class_search_indexes(filters)
        if filters.generation_code:
            lines.append(f"• Поколение — {filters.generation_code}")
        if filters.generation:
            lines.append(f"• Поколение — {filters.generation.label}")
        if filters.restyling:
            number = "" if filters.restyling == "any" else f" № {filters.restyling}"
            lines.append(f"• Рестайлинг{number} обязателен")
        if filters.power_hp is not None:
            lines.append(f"• Мощность — от {filters.power_hp} л.с.")
        if filters.engine_volume_cm3:
            lines.append(f"• Объём двигателя — {filters.engine_volume_cm3} см³")
        if filters.nominal_engine_volume_cm3:
            liters = f"{filters.nominal_engine_volume_cm3 / 1000:.1f}".replace(".", ",")
            lines.append(f"• Объём двигателя — {liters} л (номинально)")
        if engine := filters.catalog_engine:
            facts = []
            if engine.displacement_cm3 and filters.engine_volume_cm3 is None:
                facts.append(f"{engine.displacement_cm3} см³")
            if engine.power_hp and filters.power_hp is None:
                powers = ", ".join(str(hp) for hp in sorted(set(engine.power_hp)))
                facts.append(f"{powers} л.с.")
            if engine.marketplace_fuels and not filters.fuel_type:
                facts.extend(_FUELS[fuel] for fuel in dict.fromkeys(engine.marketplace_fuels))
            if engine.drive and not filters.drive:
                facts.append(
                    {"full": "полный привод", "front": "передний привод", "rear": "задний привод"}[
                        engine.drive
                    ]
                )
            if facts:
                lines.append("• По данным каталога для поиска — " + ", ".join(facts))
        if filters.trim:
            lines.append(f"• Название комплектации — {filters.trim}")
        if filters.trim_level == "maximum":
            lines.append("• Комплектация — максимальная для данного рынка и двигателя")
        if len(indexes) > 1:
            variants = ", ".join(f"E {index}" for index in indexes)
            lines.append(f"• Отдельные поиски — {variants}")
        elif filters.modification:
            lines.append(f"• Модификация — {filters.modification}")
        if filters.search_colors:
            colors = " или ".join(COLOR_NAMES.get(color, color) for color in filters.search_colors)
            lines.append(f"• Цвет кузова — {colors}")
        requested = photo_color_requirements(filters)
        for color, finish in requested.body.coatings:
            if label := finish.description():
                lines.append(f"• Покрытие кузова ({COLOR_NAMES.get(color, color)}) — {label}")
        for label, rule in (("кузова", requested.body), ("салона", requested.interior)):
            if rule.allowed and (label == "салона" or not filters.search_colors):
                names = " или ".join(COLOR_NAMES.get(color, color) for color in rule.allowed)
                lines.append(f"• Цвет {label} — {names}")
            if rule.excluded:
                names = ", ".join(COLOR_NAMES.get(color, color) for color in rule.excluded)
                lines.append(f"• Исключены цвета {label} — {names}")
        if filters.fuel_type:
            fuels = " или ".join(
                _FUELS.get(fuel, fuel) for fuel in fuel_alternatives(filters.fuel_type)
            )
            lines.append(f"• Топливо — {fuels}")
        options = bool(
            filters.trim
            or filters.trim_level
            or filters.search_colors
            or requested.body.allowed
            or requested.interior.allowed
        )
        attempt = []
        if filters.model_year is not None:
            attempt.append(f"Модельный год — {filters.model_year}")
        if generation := catalog_model_year(filters):
            attempt.append(f"Поколение по каталогу — {generation.generation_labels[0]}")
        if filters.year_from is not None and filters.year_to is not None:
            year = (
                str(filters.year_from)
                if filters.year_from == filters.year_to
                else f"{filters.year_from}–{filters.year_to}"
            )
            attempt.append(f"Год выпуска — {year}")
        elif filters.year_from is not None:
            attempt.append(f"Год выпуска — от {filters.year_from}")
        elif filters.year_to is not None:
            attempt.append(f"Год выпуска — до {filters.year_to}")
        if filters.search_max_mileage_km is not None:
            mileage = f"{filters.search_max_mileage_km:,}".replace(",", " ")
            attempt.append(f"Пробег — до {mileage} км")
        if filters.search_recent_days is not None:
            attempt.append(f"Период публикации — последние {filters.search_recent_days} дн.")
        if self._search_lines:
            if self._requested_options and not options:
                attempt.append("без пожеланий по цвету и комплектации")
            self._search_lines += ("• Повторный поиск. " + ", ".join(attempt),)
            return
        self._requested_options = options
        lines.extend(f"• {part}" for part in attempt)
        if filters.search_in_stock:
            lines.append("• Наличие — в наличии, непроданные")
        if filters.search_no_damage:
            lines.append("• Состояние — не битые")
        self._search_lines = tuple(lines)

    def observe(
        self,
        listing: CarListing,
        *,
        reason: str | None = None,
        manual_review: bool = False,
        preliminary_match: bool = False,
    ) -> None:
        """Добавляет найденную карточку или сохраняет последнюю причину отказа."""
        key = (listing.source, listing.external_id)
        if reason is None and key in self._entries:
            return
        if reason is not None:
            log.info(
                "Решение по объявлению source=%s id=%s manual_review=%s preliminary_match=%s: %s",
                listing.source,
                listing.external_id,
                manual_review,
                preliminary_match,
                reason,
            )
        self._entries[key] = self._decision(listing, reason, manual_review, preliminary_match)

    @staticmethod
    def _decision(
        listing: CarListing,
        reason: str | None = None,
        manual_review: bool = False,
        preliminary_match: bool = False,
    ) -> ListingDecision:
        """Фиксирует проверенную версию объявления без произвольных внешних ссылок."""
        vehicle = " ".join((listing.title or f"{listing.brand} {listing.model}").split())[:140]
        source = _SOURCES.get(listing.source, listing.source)
        reference = f"№ {listing.external_id}"
        url = None
        if listing.source_url:
            try:
                url = reference = validate_public_url(listing.source_url, _LISTING_HOSTS)
            except InvalidListing:
                pass
        caption = f"{vehicle}, {source} {reference}"
        if listing.price > 0 and listing.currency == "RUB":
            price = f"{listing.price:,.0f}".replace(",", " ")
            caption += f", {price} ₽"
        return ListingDecision(
            caption, reason, manual_review, preliminary_match, url, vehicle,
            str(listing.price) if listing.price > 0 and listing.currency == "RUB" else None,
        )

    def record_skip(self, listing: CarListing, reason: str) -> None:
        """Объясняет пропуск, не затирая отказ по проверенной карточке при расширении поиска."""
        self._skipped[(listing.source, listing.external_id)] = reason

    def record_price(self, listing: CarListing, total: Decimal) -> None:
        """Отмечает только карточки с рассчитанной ценой КП, исключая дубли проверок."""
        key = (listing.source, listing.external_id)
        self._prices[key] = total
        self._skipped.pop(key, None)
        if key not in self._entries or not self._entries[key].reason:
            self._entries[key] = self._decision(listing)

    def comparison(self, vehicle: str, selected_url: str | None) -> list[ComparedListing]:
        """Возвращает объявления с проверенными ссылками без текста исходного письма."""
        rows: list[ComparedListing] = []
        for key, entry in self._entries.items():
            selected = bool(selected_url and entry.url == selected_url)
            rows.append(
                ComparedListing(
                    vehicle=vehicle,
                    source=key[0],
                    external_id=key[1],
                    title=entry.title,
                    url=entry.url,
                    price_rub=entry.price_rub,
                    offer_rub=str(self._prices[key]) if key in self._prices else None,
                    reason=None if selected else entry.reason or self._skipped.get(key),
                    selected=selected,
                ),
            )
        return rows

    def review_urls(self) -> list[str]:
        """Возвращает только ссылки показанных карточек, без ссылок в названиях и причинах."""
        return [entry.url for entry in self._entries.values() if entry.url]

    def request_summary(self) -> str:
        """Возвращает только условия заявки без ссылок и данных найденных объявлений."""
        return "\n".join(self._search_lines)

    def summary(self, message: str | None = None) -> str:
        """Формирует текст для истории заявок и различает пустую выборку и отказы."""
        lines = [*self._search_lines, ""] if self._search_lines and message is None else []
        pending = sum(entry.manual_review for entry in self._entries.values())
        preliminary = sum(entry.preliminary_match for entry in self._entries.values())
        if message or not pending:
            lines.append(message or (
                f"Предварительно подходят по оснащению: {preliminary}."
                if preliminary else "Подходящих вариантов не найдено."
            ))
        if pending:
            lines.append(f"Карточек для ручной проверки комплектации — {pending}.")
        if not self._entries:
            return "\n".join(lines)
        lines.append(f"Найдено карточек: {len(self._entries)}.")
        lines.extend(
            f"• {entry.caption} — {entry.reason or 'Карточка не дошла до окончательного отбора.'}"
            for entry in sorted(self._entries.values(), key=lambda item: not item.manual_review)
        )
        return "\n".join(lines)
