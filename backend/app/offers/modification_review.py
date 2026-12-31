"""Проверка спорных обозначений модификаций внутри одного подбора."""

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from app.core.schema_docs import keep_public_description
from app.domain.catalog_engine import Fuel
from app.domain.errors import InvalidListing
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.urls import validate_public_url
from app.domain.vehicle_request import engine_volume
from app.offers.selection.eligibility import listing_rejections

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ModificationCase:
    """Содержит технические данные одной пары без письма и описания продавца.

    :ivar brand: Марка автомобиля.
    :ivar model: Модель автомобиля.
    :ivar listed_model: Модель из объявления.
    :ivar requested: Требование из заявки.
    :ivar model_year: Модельный год автомобиля.
    :ivar production_year: Год выпуска.
    :ivar requested_drive: Запрошенный привод.
    :ivar requested_transmission: Запрошенная коробка передач.
    :ivar requested_fuel: Запрошенное топливо.
    :ivar power_hp: Мощность двигателя в лошадиных силах.
    :ivar volume_cm3: Объём двигателя в кубических сантиметрах.
    :ivar drive: Тип привода.
    :ivar transmission: Тип коробки передач.
    :ivar fuel: Вид топлива.
    :ivar labels: Варианты названий.
    """

    brand: str
    model: str
    listed_model: str
    requested: str
    model_year: int | None
    production_year: int
    requested_drive: str | None
    requested_transmission: str | None
    requested_fuel: str | None
    power_hp: Decimal
    volume_cm3: int | None
    drive: str | None
    transmission: str | None
    fuel: str | None
    labels: tuple[str, ...]


class ModificationDecision(BaseModel, json_schema_extra=keep_public_description):
    """Связывает вывод каталога с номером пары и дословными признаками карточки.

    :cvar model_config: Параметры проверки и сериализации модели.
    :ivar index: Индекс элемента с нуля.
    :ivar verdict: Решение по результатам проверки.
    :ivar badge: Метка в объявлении.
    :ivar catalog_fuels: Виды топлива по каталогу.
    :ivar drive_quote: Фрагмент о приводе.
    :ivar transmission_quote: Фрагмент о коробке передач.
    :ivar source: Источник данных.
    """

    model_config = ConfigDict(extra="forbid", strict=True)
    index: int = Field(ge=0)
    verdict: Literal["typo", "alias", "different", "uncertain"]
    badge: str | None
    catalog_fuels: list[Fuel]
    drive_quote: str | None
    transmission_quote: str | None
    source: str | None


class ModificationCatalog(Protocol):
    """Сверяет обозначения с заводскими данными по годам и рынкам."""

    async def compare(self, cases: list[ModificationCase]) -> list[ModificationDecision]:
        """Возвращает решения с индексами от нуля, при недоступности каталога — пустой список.

        :param cases: Варианты для проверки.
        :returns: Решения о соответствии модификаций.
        """
        ...


def _strict_request(filters: CarSearchFilters) -> bool:
    """Не допускает исправления явно обязательного обозначения или запрета замены.

    :param filters: Условия поиска автомобиля.
    :returns: True, если необходимо строгое совпадение.
    """
    text = f"{filters.search_request} {filters.preferences}"
    badge = re.escape(filters.modification or "")
    return bool(
        re.search(
            rf"\b(?:только|строго|именно|исключительно)\s+{badge}(?!\w)|"
            r"\b(?:атмосферн\w*|без\s+(?:турб\w*|наддува|замен\w*|аналог\w*)|"
            r"не\s+предлагать\s+аналог\w*)\b",
            text,
            re.I,
        )
    )


def _comparison(
    original: CarSearchFilters,
    listing: CarListing,
    reasons: list[str],
    *,
    model_year: int | None,
) -> ModificationCase | None:
    """Сверяет обозначение из заявки после проверки года и пробега текущей попытки.

    :param original: Условия поиска автомобиля.
    :param listing: Карточка объявления.
    :param reasons: Причины отклонения.
    :param model_year: Модельный год автомобиля.
    :returns: Сведения для сравнения модификаций, если есть, иначе None.
    """
    if "modification" not in reasons or set(reasons) - {"modification", "drive", "transmission"}:
        return None
    if not original.brand or not original.model or not original.modification:
        return None
    if not listing.year or not listing.power_hp or _strict_request(original):
        return None
    engine = original.catalog_engine
    if original.power_hp is not None:
        if listing.power_hp != original.power_hp:
            return None
    elif not engine or listing.power_hp not in engine.power_hp:
        return None
    volume = engine_volume(listing)
    expected = original.engine_volume_cm3
    if (
        expected
        and volume != expected
        and (not volume or expected % 100 or (volume + 50) // 100 != expected // 100)
    ):
        return None
    attrs = listing.extra.get("attributes")
    attrs = attrs if isinstance(attrs, dict) else {}
    drive = str(attrs.get("Привод") or "").strip() or None
    if ("drive" in reasons and drive) or ("transmission" in reasons and listing.transmission):
        return None
    labels = tuple(
        value.strip()
        for value in (
            listing.title,
            listing.extra.get("equipment_display"),
            attrs.get("Модификация"),
            attrs.get("Двигатель"),
            attrs.get("Комплектация"),
            attrs.get("Поколение"),
            attrs.get("Рынок"),
            attrs.get("Рынок сбыта"),
        )
        if isinstance(value, str) and value.strip()
    )
    if not labels:
        return None
    return ModificationCase(
        brand=original.brand,
        model=original.model,
        listed_model=listing.model,
        requested=original.modification,
        model_year=model_year,
        production_year=listing.year,
        requested_drive=original.drive,
        requested_transmission=original.transmission,
        requested_fuel=original.fuel_type,
        power_hp=listing.power_hp,
        volume_cm3=volume,
        drive=drive,
        transmission=listing.transmission,
        fuel=listing.fuel_type,
        labels=labels,
    )


def _quoted(case: ModificationCase, quote: str | None) -> bool:
    """Проверяет целое обозначение в одном из полей карточки.

    :param case: Вариант для проверки.
    :param quote: Заявка на КП.
    :returns: True, если цитата найдена в источнике.
    """
    if not quote or not quote.strip():
        return False
    pattern = rf"(?<!\w){re.escape(quote.strip())}(?!\w)"
    return any(re.search(pattern, label, re.I) for label in case.labels)


def _confirmed(
    case: ModificationCase,
    decision: ModificationDecision,
    filters: CarSearchFilters,
) -> bool:
    """Требует источник и подтверждение каждого признака, отсутствующего в отдельных полях.

    :param case: Вариант для проверки.
    :param decision: Решение оператора.
    :param filters: Условия поиска автомобиля.
    :returns: True, если данные подтверждены.
    """
    if decision.verdict not in ("alias", "typo") or not decision.source:
        return False
    try:
        validate_public_url(decision.source)
    except InvalidListing:
        return False
    if not decision.badge or not _quoted(case, decision.badge):
        return False
    if case.fuel and case.fuel not in decision.catalog_fuels:
        return False
    if decision.badge.casefold().strip() in (case.brand.casefold(), case.model.casefold()):
        return False
    # Одинаковая мощность не даёт оснований заменять один цифровой индекс другим.
    digits = r"(?<![\d.,])\d{2,}(?![\d.,])"
    requested = set(re.findall(digits, case.requested))
    if not requested.issubset(re.findall(digits, decision.badge)):
        return False
    if case.requested_drive and not case.drive and not _quoted(case, decision.drive_quote):
        return False
    needs_gearbox = case.requested_transmission and not case.transmission
    if needs_gearbox and not _quoted(case, decision.transmission_quote):
        return False
    text = f"{filters.search_request} {filters.preferences}"
    return not any(
        re.search(rf"\b(?:без|кроме|не|исключить|не предлагать)\s+{re.escape(token)}\b", text, re.I)
        for token in re.findall(r"\w+", decision.badge)
    )


@dataclass
class ModificationReview:
    """Проверяет каждую уникальную пару один раз до изменения технических данных.

    :ivar original: Условия поиска автомобиля.
    :ivar catalog: Справочник для проверки данных.
    :ivar accepted: Принятые варианты.
    """

    original: CarSearchFilters
    catalog: ModificationCatalog | None
    accepted: dict[ModificationCase, bool] = field(default_factory=dict, init=False)

    async def rejections(
        self,
        listings: Sequence[CarListing],
        filters: CarSearchFilters,
    ) -> list[list[str]]:
        """Проверяет год по фильтрам попытки, а обозначение и запреты замены по заявке.

        :param listings: Карточки объявлений для обработки.
        :param filters: Условия поиска автомобиля.
        :returns: Причины отклонения по кандидатам.
        """
        reasons = [list(dict.fromkeys(listing_rejections(car, filters))) for car in listings]
        if self.catalog is None or not self.original.modification:
            return reasons
        cases = [
            _comparison(self.original, car, rejected, model_year=filters.model_year)
            for car, rejected in zip(listings, reasons, strict=True)
        ]
        pending = list(dict.fromkeys(c for c in cases if c is not None and c not in self.accepted))
        if pending:
            decisions = await self.catalog.compare(pending)
            for index, case in enumerate(pending):
                matches = [item for item in decisions if item.index == index]
                accepted = len(matches) == 1 and _confirmed(case, matches[0], self.original)
                self.accepted[case] = accepted
                log.info(
                    "Сверка модификации: решение=%s подтверждено=%s",
                    matches[0].verdict if len(matches) == 1 else "uncertain",
                    accepted,
                )
        for comparison, rejected in zip(cases, reasons, strict=True):
            if comparison is not None and self.accepted[comparison]:
                rejected.clear()
        return reasons
