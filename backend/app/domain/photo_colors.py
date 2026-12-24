"""Пожелания к цвету кузова и обивки для проверки по фотографиям."""

import re
from dataclasses import dataclass

from app.domain.schemas import CarSearchFilters
from app.domain.taxonomy import COLORS, color_alternatives, normalize_taxonomy

COLOR_NAMES = {
    "black": "чёрный",
    "red": "красный",
    "grey": "серый",
    "beige": "бежевый",
    "brown": "коричневый",
    "white": "белый",
    "blue": "синий",
    "green": "зелёный",
    "silver": "серебристый",
    "yellow": "жёлтый",
    "orange": "оранжевый",
}

_STEMS = {
    "черн": "black",
    "бел": "white",
    "сер": "grey",
    "серебрист": "silver",
    "син": "blue",
    "голуб": "blue",
    "красн": "red",
    "зелен": "green",
    "коричнев": "brown",
    "бежев": "beige",
    "желт": "yellow",
    "оранжев": "orange",
}
_COLOR = re.compile(
    r"\b("
    + "|".join(_STEMS)
    + r")(?:ый|ий|ой|ая|яя|ое|ее|ую|юю|ом|ем|ого|его|ым|им|ые|ие|ых|их)\b",
)
_INTERIOR = re.compile(r"\b(?:салон|обивк|интерьер|сиден)\w*\b")
_LIGHT_SEAT_COLORS = ("white", "beige")
_LIGHT_INTERIOR = re.compile(
    r"\bсветл(?:ый|ого|ым|ом|ая|ой|ую|ые|ых|ыми)\s+(?:салон|обивк|интерьер|сиден)\w*\b"
    r"|\b(?:салон|обивка|интерьер|сиденья)\s*[:—-]?\s+светл(?:ый|ая|ые)\b",
)
_ACCESSORY = re.compile(
    r"\b(?:диск\w*|суппорт\w*|строчк\w*|потол\w*|декор\w*|молдинг\w*|крыш[аиуей]|edition)\b",
)
_NEGATION = re.compile(r"\b(?:не|кроме|исключая|без)\b")


@dataclass(frozen=True)
class ColorRule:
    """Задаёт допустимые альтернативы и запреты для одной части машины."""

    allowed: tuple[str, ...] = ()
    excluded: tuple[str, ...] = ()

    @property
    def requested(self) -> bool:
        """Показывает, требуется ли подтверждение по снимкам."""
        return bool(self.allowed or self.excluded)

    def accepts(self, observed: str | None) -> bool:
        """Требует известный разрешённый цвет только при наличии пожеланий."""
        return not self.requested or (
            observed in COLORS
            and observed not in self.excluded
            and (not self.allowed or observed in self.allowed)
        )


@dataclass(frozen=True)
class PhotoColorRequirements:
    """Хранит независимые условия для кузова и салона."""

    body: ColorRule = ColorRule()
    interior: ColorRule = ColorRule()

    @property
    def requested(self) -> bool:
        """Показывает, нужен ли контроль цвета до формирования КП."""
        return self.body.requested or self.interior.requested


def _canonical(values: list[str]) -> tuple[str, ...]:
    """Нормализует список и сохраняет незнакомые оттенки без догадок о совпадении."""
    return tuple(dict.fromkeys(color for value in values for color in color_alternatives(value)))


def _seat_colors(values: list[str]) -> tuple[str, ...]:
    """Раскрывает пожелание к светлой обивке, в том числе в сохранённых фильтрах."""
    colors: list[str] = []
    for color in _canonical(values):
        if color in {"light", "светлый", "светлая", "светлые"}:
            colors.extend(_LIGHT_SEAT_COLORS)
        else:
            colors.append(color)
    return tuple(dict.fromkeys(colors))


def photo_color_requirements(filters: CarSearchFilters) -> PhotoColorRequirements:
    """Собирает условия проверки, не сужая выдачу площадок по необязательным цветам."""
    return PhotoColorRequirements(
        body=ColorRule(
            tuple(color_alternatives(filters.color)) or _canonical(filters.preferred_body_colors),
            _canonical(filters.excluded_body_colors),
        ),
        interior=ColorRule(
            _seat_colors(filters.interior_colors),
            _seat_colors(filters.excluded_interior_colors),
        ),
    )


def _named_colors(fragment: str) -> list[str]:
    """Распознаёт русские падежные формы и канонические названия в пожеланиях."""
    result = []
    for word in re.findall(r"\w+", fragment):
        match = _COLOR.fullmatch(word)
        color = _STEMS[match[1]] if match else normalize_taxonomy("color", word)
        if color and color in COLORS:
            result.append(color)
    return list(dict.fromkeys(result))


def _interior_from_text(text: str) -> list[str]:
    """Восстанавливает явное пожелание к обивке, когда оно пропущено при разборе."""
    for fragment in re.split(r"[\n;.!?,]", text):
        if (
            not _INTERIOR.search(fragment)
            or _NEGATION.search(fragment)
            or _ACCESSORY.search(fragment)
        ):
            continue
        if re.search(r"\b(?:кузов|внешн|снаружи)\w*\b", fragment):
            continue
        colors = _named_colors(fragment)
        if not colors and _LIGHT_INTERIOR.search(fragment):
            return list(_LIGHT_SEAT_COLORS)
        if len(colors) == 1 or re.search(r"\b(?:или|либо)\b", fragment):
            return colors
    return []


def complete_color_request(filters: CarSearchFilters) -> None:
    """Дополняет разбор письма по паре «кузов на салоне» и пожеланиям старого формата."""
    text = filters.search_request.casefold().replace("ё", "е")
    for match in _COLOR.finditer(text):
        link = re.match(r"\s+на\s+", text[match.end() :])
        if link and (seat := _COLOR.match(text, match.end() + link.end())):
            if re.search(r"\b(?:не|кроме|без)\s+$", text[: match.start()]):
                continue
            body = _STEMS[match[1]]
            if filters.preferred_body_colors or re.search(
                r"(?:желательно|предпочтительно)\s+$",
                text[: match.start()],
            ):
                if body not in filters.preferred_body_colors:
                    filters.preferred_body_colors = [body]
                filters.color = None
            elif body not in color_alternatives(filters.color):
                filters.color = body
            if _STEMS[seat[1]] not in _canonical(filters.interior_colors):
                filters.interior_colors = [_STEMS[seat[1]]]
            return
    preferences = filters.preferences.casefold().replace("ё", "е")
    if not filters.interior_colors and not filters.excluded_interior_colors:
        filters.interior_colors = _interior_from_text(text) or _interior_from_text(preferences)
    for fragment in re.split(r"[\n;.!?,]", preferences):
        if _NEGATION.search(fragment) or _ACCESSORY.search(fragment) or _INTERIOR.search(fragment):
            continue
        if (
            not filters.color
            and not filters.preferred_body_colors
            and not filters.excluded_body_colors
        ):
            filters.preferred_body_colors = _named_colors(fragment)
