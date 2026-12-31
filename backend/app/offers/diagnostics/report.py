"""Сводка решений по объявлениям для сотрудника, обрабатывающего заявку."""

import logging
import re
from contextlib import suppress
from dataclasses import dataclass, field
from decimal import Decimal

from app.domain.errors import InvalidListing
from app.domain.photo_colors import (
    COLOR_NAMES,
    PaintFinish,
    PhotoColorRequirements,
    photo_color_requirements,
)
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.urls import validate_public_url
from app.offers.diagnostics.formatting import attempt_details, has_preferences, initial_search
from app.offers.progress import ComparedListing, ProviderResults

_DEFAULT_FINISH = PaintFinish()
_SOURCES = {"auto_ru": "Авто.ру", "drom": "Дром", "avito": "Авито", "avtonika": "Авито"}
log = logging.getLogger(__name__)
_LISTING_HOSTS = {"auto.ru", "auto.drom.ru", "www.avito.ru"}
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
    """Переводит коды проверки фильтров в короткие объяснения для админки.

    :param reasons: Причины отклонения.
    :param listing_city: Город из объявления.
    :param requested_city: Город из заявки.
    :returns: Причина отклонения по фильтрам.
    """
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
    """Различает запрещённый цвет салона и отсутствие подтверждения.

    :param reason: Причина принятого решения.
    :param checked_photos: Проверенные снимки.
    :param photo_color: Цвет по результату проверки фотографии.
    :returns: Причина отклонения по салону.
    """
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
    finish: PaintFinish = _DEFAULT_FINISH,
) -> str | None:
    """Различает несовпадение, прямой запрет и отсутствие подтверждения по снимкам.

    :param colors: Требования к цвету кузова и салона.
    :param body: Цвет кузова по снимкам.
    :param interior: Цвет салона по снимкам.
    :param finish: Характер покрытия кузова.
    :returns: Причина отклонения по снимку, если есть, иначе None.
    """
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
    """Читает только ссылки из строк карточек старой сводки, исключая текст отказов.

    :param summary: Краткое описание результата.
    :returns: Ссылки из прежнего формата проверки.
    """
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
    """Хранит видимое обозначение объявления и причину, по которой не подготовлено КП.

    :ivar caption: Подпись к изображению.
    :ivar reason: Причина принятого решения.
    :ivar manual_review: Требуется ли проверка оператором.
    :ivar preliminary_match: Предварительное совпадение.
    :ivar url: Адрес ресурса.
    :ivar title: Заголовок для отображения.
    :ivar price_rub: Цена предложения в рублях.
    """

    caption: str
    reason: str | None = None
    manual_review: bool = False
    preliminary_match: bool = False
    url: str | None = None
    title: str = ""
    price_rub: str | None = None


@dataclass
class OfferDiagnostics:
    """Собирает решения по объявлениям одного поиска без записи в базу.

    :ivar _entries: Накопленные записи.
    :ivar _prices: Собранные цены.
    :ivar _skipped: Пропущенные варианты.
    :ivar _search_lines: Строки отчёта о поиске.
    :ivar _requested_options: Запрошенные опции.
    :ivar _found: Найденные варианты.
    :ivar _failures: Ошибки обработки.
    :ivar budget_rub: Бюджет клиента в рублях.
    """

    _entries: dict[tuple[str, str], ListingDecision] = field(default_factory=dict)
    _prices: dict[tuple[str, str], Decimal] = field(default_factory=dict)
    _skipped: dict[tuple[str, str], str] = field(default_factory=dict)
    _search_lines: tuple[str, ...] = ()
    _requested_options: bool = False

    _found: dict[str, set[tuple[str, str]]] = field(default_factory=dict)
    _failures: dict[str, str] = field(default_factory=dict)
    budget_rub: Decimal | None = None

    def record_listings(self, name: str, listings: list[CarListing]) -> None:
        """Объединяет выдачи при расширении поиска до фильтрации и проверки карточек.

        :param name: Имя для поиска или отображения.
        :param listings: Карточки объявлений для обработки.
        """
        identifiers = self._found.setdefault(name, set())
        identifiers.update((item.source, item.external_id) for item in listings)

    def record_failure(self, name: str, reason: str) -> None:
        """Запоминает безопасную причину отказа, не обнуляя частичную выдачу.

        :param name: Имя для поиска или отображения.
        :param reason: Причина принятого решения.
        """
        self._failures[name] = reason

    def include_results(self, other: "OfferDiagnostics") -> None:
        """Добавляет выдачу автомобиля к итогам письма без повторного подсчёта объявлений.

        :param other: Второй вариант для сравнения.
        """
        for name, found in other._found.items():
            self._found.setdefault(name, set()).update(found)
        self._failures.update(other._failures)

    def search_results(self) -> ProviderResults:
        """Отличает пустую выдачу от сбоя без единого успешного поиска.

        :returns: Итоги поиска по площадкам.
        """
        return {
            name: {
                "count": len(self._found[name]) if name in self._found else None,
                "failure": self._failures.get(name),
            }
            for name in sorted(self._found.keys() | self._failures.keys())
        }

    def record_search(self, filters: CarSearchFilters) -> None:
        """Сохраняет исходные условия и краткую историю расширения поиска.

        :param filters: Условия поиска автомобиля.
        """
        requested = photo_color_requirements(filters)
        options = has_preferences(filters, requested)
        attempt = attempt_details(filters)
        if self._search_lines:
            if self._requested_options and not options:
                attempt.append("без пожеланий по цвету и комплектации")
            self._search_lines += ("• Повторный поиск. " + ", ".join(attempt),)
            return
        self._requested_options = options
        self._search_lines = initial_search(filters, requested, attempt)

    def observe(
        self,
        listing: CarListing,
        *,
        reason: str | None = None,
        manual_review: bool = False,
        preliminary_match: bool = False,
    ) -> None:
        """Добавляет найденную карточку или сохраняет последнюю причину отказа.

        :param listing: Карточка объявления.
        :param reason: Причина принятого решения.
        :param manual_review: Требуется ли проверка оператором.
        :param preliminary_match: Предварительное совпадение.
        """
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
        """Фиксирует проверенную версию объявления без произвольных внешних ссылок.

        :param listing: Карточка объявления.
        :param reason: Причина принятого решения.
        :param manual_review: Требуется ли проверка оператором.
        :param preliminary_match: Предварительное совпадение.
        :returns: Причина выбора или отклонения.
        """
        vehicle = " ".join((listing.title or f"{listing.brand} {listing.model}").split())[:140]
        source = _SOURCES.get(listing.source, listing.source)
        reference = f"№ {listing.external_id}"
        url = None
        if listing.source_url:
            with suppress(InvalidListing):
                url = reference = validate_public_url(listing.source_url, _LISTING_HOSTS)
        caption = f"{vehicle}, {source} {reference}"
        if listing.price > 0 and listing.currency == "RUB":
            price = f"{listing.price:,.0f}".replace(",", " ")
            caption += f", {price} ₽"
        return ListingDecision(
            caption,
            reason,
            manual_review,
            preliminary_match,
            url,
            vehicle,
            str(listing.price) if listing.price > 0 and listing.currency == "RUB" else None,
        )

    def record_skip(self, listing: CarListing, reason: str) -> None:
        """Объясняет пропуск, не затирая отказ по проверенной карточке при расширении поиска.

        :param listing: Карточка объявления.
        :param reason: Причина принятого решения.
        """
        self._skipped[(listing.source, listing.external_id)] = reason

    def record_price(self, listing: CarListing, total: Decimal) -> None:
        """Отмечает только карточки с рассчитанной ценой КП, исключая дубли проверок.

        :param listing: Карточка объявления.
        :param total: Итоговая стоимость в рублях.
        """
        key = (listing.source, listing.external_id)
        self._prices[key] = total
        self._skipped.pop(key, None)
        if key not in self._entries or not self._entries[key].reason:
            self._entries[key] = self._decision(listing)

    def comparison(self, vehicle: str, selected_url: str | None) -> list[ComparedListing]:
        """Возвращает объявления с проверенными ссылками без текста исходного письма.

        :param vehicle: Обозначение автомобиля.
        :param selected_url: Ссылка выбранного объявления.
        :returns: Сравнение рассмотренных объявлений.
        """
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
        """Возвращает только ссылки показанных карточек, без ссылок в названиях и причинах.

        :returns: Ссылки для проверки.
        """
        return [entry.url for entry in self._entries.values() if entry.url]

    def request_summary(self) -> str:
        """Возвращает только условия заявки без ссылок и данных найденных объявлений.

        :returns: Сводка заявки.
        """
        return "\n".join(self._search_lines)

    def summary(self, message: str | None = None) -> str:
        """Формирует текст для истории заявок и различает пустую выборку и отказы.

        :param message: Сообщение для обработки.
        :returns: Краткое описание результата.
        """
        lines = [*self._search_lines, ""] if self._search_lines and message is None else []
        pending = sum(entry.manual_review for entry in self._entries.values())
        preliminary = sum(entry.preliminary_match for entry in self._entries.values())
        if message or not pending:
            lines.append(
                message
                or (
                    f"Предварительно подходят по оснащению: {preliminary}."
                    if preliminary
                    else "Подходящих вариантов не найдено."
                )
            )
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
