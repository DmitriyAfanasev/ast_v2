"""Пожелания к цвету кузова и обивки для проверки по фотографиям."""

import re
from dataclasses import dataclass, replace

from app.domain.schemas import CarListing, CarSearchFilters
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
    "purple": "фиолетовый",
    "pink": "розовый",
    "gold": "золотой",
    "turquoise": "бирюзовый",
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
    "фиолетов": "purple",
    "розов": "pink",
    "золот": "gold",
    "бирюзов": "turquoise",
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

FINISH_NAMES = {
    "matte": "матовое",
    "gloss": "глянцевое",
    "metallic": "металлик",
    "pearl": "перламутр",
}
_FINISH = re.compile(
    r"\b(?:(?P<matte>(?:полу[ -]?)?матов\w*|мат|сатин\w*|satin|(?:semi[ -]?)?matt?e?)"
    r"|(?P<gloss>глянц\w*|глянец|glossy?)|(?P<metallic>металл?ик|metallic)"
    r"|(?P<pearl>перламутр\w*|жемчужн\w*|pearl(?:escent)?))\b",
    re.I,
)


@dataclass(frozen=True)
class PaintFinish:
    """Различает блеск поверхности и эффект краски, которые могут сочетаться.

    :ivar sheen: Степень блеска покрытия.
    :ivar effect: Эффект окраски.
    """

    sheen: str | None = None
    effect: str | None = None

    def __post_init__(self) -> None:
        """Объединяет сатин и полуматовый финиш с матовым до сверки разных снимков."""
        if self.sheen in ("satin", "semi-matte", "semi_matte", "semimatte"):
            object.__setattr__(self, "sheen", "matte")

    def matches(self, observed: "PaintFinish") -> bool:
        """Проверяет только запрошенные признаки, требуя подтверждения каждого.

        :param observed: Значение, полученное при проверке.
        :returns: True, если выполнены условия сопоставления.
        """
        return (not self.sheen or self.sheen == observed.sheen) and (
            not self.effect or self.effect == observed.effect
        )

    def conflicts(self, observed: "PaintFinish") -> bool:
        """Отличает подтверждённое несовпадение от нехватки ракурсов.

        :param observed: Значение, полученное при проверке.
        :returns: True, если данные противоречат друг другу.
        """
        return any(
            wanted is not None and actual is not None and wanted != actual
            for wanted, actual in ((self.sheen, observed.sheen), (self.effect, observed.effect))
        )

    def description(self) -> str:
        """Возвращает понятное оператору описание покрытия.

        :returns: Описание для отображения.
        """
        return ", ".join(FINISH_NAMES[key] for key in (self.sheen, self.effect) if key)


def _paint_option(value: str) -> tuple[str, PaintFinish]:
    """Отделяет покрытие от базового цвета независимо от порядка слов.

    :param value: Исходное значение для проверки.
    :returns: Цвет и тип покрытия.
    """
    tags = {match.lastgroup for match in _FINISH.finditer(value)}
    if not tags:
        return value, PaintFinish()
    base = _FINISH.sub(" ", value).strip(" -–—()")
    colors = _named_colors(base)
    if len(colors) != 1 or _NEGATION.search(value):
        return value, PaintFinish()
    sheen = next((key for key in ("matte", "gloss") if key in tags), None)
    effect = next((key for key in ("metallic", "pearl") if key in tags), None)
    return colors[0], PaintFinish(sheen, effect)


def base_body_colors(value: str | None) -> list[str]:
    """Оставляет площадкам только базовые цвета без требований к покрытию.

    :param value: Исходное значение для проверки.
    :returns: Базовые цвета кузова.
    """
    return list(dict.fromkeys(_paint_option(part)[0] for part in color_alternatives(value)))


@dataclass(frozen=True)
class ColorRule:
    """Задаёт допустимые альтернативы и запреты для одной части машины.

    :ivar allowed: Допустимые варианты.
    :ivar excluded: Исключённые варианты.
    :ivar coatings: Виды лакокрасочного покрытия.
    """

    allowed: tuple[str, ...] = ()
    excluded: tuple[str, ...] = ()
    coatings: tuple[tuple[str, PaintFinish], ...] = ()

    def finishes(self, color: str | None) -> tuple[PaintFinish, ...]:
        """Возвращает допустимые покрытия конкретного цвета из альтернатив заявки.

        :param color: Цвет кузова.
        :returns: Допустимые виды покрытия.
        """
        return tuple(finish for base, finish in self.coatings if base == color)

    @property
    def requested(self) -> bool:
        """Показывает, требуется ли подтверждение по снимкам.

        :returns: True, если требование задано.
        """
        return bool(self.allowed or self.excluded)

    def accepts(self, observed: str | None) -> bool:
        """Требует известный разрешённый цвет только при наличии пожеланий.

        :param observed: Значение, полученное при проверке.
        :returns: True, если вариант удовлетворяет условиям.
        """
        return not self.requested or (
            observed in COLORS
            and observed not in self.excluded
            and (not self.allowed or observed in self.allowed)
        )


@dataclass(frozen=True)
class PhotoColorRequirements:
    """Хранит независимые условия для кузова и салона.

    :ivar body: Требования к цвету кузова.
    :ivar interior: Требования к салону.
    :ivar catalog_interior: Цвет салона по каталогу.
    """

    body: ColorRule = ColorRule()
    interior: ColorRule = ColorRule()
    catalog_interior: str | None = None

    def for_listing(self, listing: CarListing) -> "PhotoColorRequirements":
        """Допускает тёмный салон как чёрный только для конкретной непротиворечивой карточки.

        :param listing: Карточка объявления.
        :returns: Требования к цветам конкретной карточки.
        """
        requested = "black" in self.interior.allowed and self.interior.accepts("black")
        color = "black" if requested and _dark_interior(listing) else None
        return replace(self, catalog_interior=color)

    @property
    def requested(self) -> bool:
        """Показывает, нужен ли контроль цвета до формирования КП.

        :returns: True, если требование задано.
        """
        return self.body.requested or self.interior.requested


def _canonical(values: list[str]) -> tuple[str, ...]:
    """Нормализует список и сохраняет незнакомые оттенки без догадок о совпадении.

    :param values: Значения для обработки.
    :returns: Варианты для сопоставления.
    """
    return tuple(dict.fromkeys(color for value in values for color in color_alternatives(value)))


def _seat_colors(values: list[str]) -> tuple[str, ...]:
    """Раскрывает пожелание к светлой обивке, в том числе в сохранённых фильтрах.

    :param values: Значения для обработки.
    :returns: Цвета обивки.
    """
    colors: list[str] = []
    for color in _canonical(values):
        if color in {"light", "светлый", "светлая", "светлые"}:
            colors.extend(_LIGHT_SEAT_COLORS)
        else:
            colors.append(color)
    return tuple(dict.fromkeys(colors))


def photo_color_requirements(filters: CarSearchFilters) -> PhotoColorRequirements:
    """Собирает условия проверки, не сужая выдачу площадок по необязательным цветам.

    :param filters: Условия поиска автомобиля.
    :returns: Требования к цветам для проверки снимков.
    """
    values = tuple(color_alternatives(filters.color)) or _canonical(filters.preferred_body_colors)
    options = tuple(_paint_option(value) for value in values)
    return PhotoColorRequirements(
        body=ColorRule(
            tuple(dict.fromkeys(base for base, _ in options)),
            _canonical(filters.excluded_body_colors),
            options if any(finish != PaintFinish() for _, finish in options) else (),
        ),
        interior=ColorRule(
            _seat_colors(filters.interior_colors),
            _seat_colors(filters.excluded_interior_colors),
        ),
    )


def _named_colors(fragment: str) -> list[str]:
    """Распознаёт русские падежные формы и канонические названия в пожеланиях.

    :param fragment: Фрагмент исходного текста.
    :returns: Распознанные названия цветов.
    """
    result = []
    for word in re.findall(r"\w+", fragment):
        match = _COLOR.fullmatch(word)
        color = _STEMS[match[1]] if match else normalize_taxonomy("color", word)
        if color and color in COLORS:
            result.append(color)
    return list(dict.fromkeys(result))


def _dark_interior(listing: CarListing) -> bool:
    """Сверяет опцию «Тёмный салон» с цветом обивки в карточке и тексте продавца.

    :param listing: Карточка объявления.
    :returns: True, если салон тёмный.
    """
    catalog = listing.extra.get("catalog_equipment")
    options = list(listing.equipment)
    if isinstance(catalog, list):
        options.extend(item for item in catalog if isinstance(item, str))
    labels = {" ".join(item.lower().replace("ё", "е").split()) for item in options}
    if "темный салон" not in labels:
        return False
    attributes = listing.extra.get("attributes")
    if isinstance(attributes, dict):
        for key in ("Цвет салона", "Цвет обивки", "Цвет интерьера"):
            value = attributes.get(key)
            if isinstance(value, str) and value.strip():
                color = value.lower().replace("ё", "е").strip()
                if color not in {"темный", "темная", "dark"} and _named_colors(color) != ["black"]:
                    return False
    text = listing.description_original.lower().replace("ё", "е")
    for part in [*labels, *re.split(r"[\n;.!?,]", text)]:
        if not _INTERIOR.search(part):
            continue
        if re.search(r"\b(?:светл\w*|не\s+(?:черн|темн)\w*)\s+салон\b", part):
            return False
        if re.search(r"\b(?:салон|обивка|интерьер)\s*[:—-]?\s*не\s+черн", part):
            return False
        if set(_named_colors(part)) - {"black"}:
            return False
    return True


def _interior_from_text(text: str) -> list[str]:
    """Восстанавливает явное пожелание к обивке, когда оно пропущено при разборе.

    :param text: Обрабатываемый текст.
    :returns: Цвета салона из текста.
    """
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


def _restore_paint(value: str, text: str) -> str:
    """Возвращает пропущенное при извлечении покрытие рядом с цветом кузова.

    :param value: Исходное значение для проверки.
    :param text: Обрабатываемый текст.
    :returns: Восстановленное обозначение окраски.
    """
    if value not in COLORS:
        return value
    for fragment in re.split(r"[\n;.!?,]", text):
        if _NEGATION.search(fragment) or _ACCESSORY.search(fragment):
            continue
        for match in _FINISH.finditer(fragment):
            before = re.search(r"\w+[\s-]+$", fragment[: match.start()])
            after = re.match(r"[\s-]+\w+", fragment[match.end() :])
            for word in (before, after):
                if word and _named_colors(word[0]) == [value]:
                    if _INTERIOR.search(fragment) and len(_named_colors(fragment)) == 1:
                        continue
                    return f"{value} {match.lastgroup}"
    return value


def complete_color_request(filters: CarSearchFilters) -> None:
    """Дополняет разбор письма по паре «кузов на салоне» и пожеланиям старого формата.

    :param filters: Условия поиска автомобиля.
    """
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
            elif body not in base_body_colors(filters.color):
                filters.color = body
            if _STEMS[seat[1]] not in _canonical(filters.interior_colors):
                filters.interior_colors = [_STEMS[seat[1]]]
            break
    else:
        _complete_preferences(filters, text)
    if _FINISH.search(text):
        if filters.color:
            filters.color = " или ".join(
                _restore_paint(color, text) for color in color_alternatives(filters.color)
            )
        filters.preferred_body_colors = [
            _restore_paint(color, text) for color in filters.preferred_body_colors
        ]


def _complete_preferences(filters: CarSearchFilters, text: str) -> None:
    """Восстанавливает пожелания к цветам из свободного текста заявки.

    :param filters: Условия поиска автомобиля.
    :param text: Обрабатываемый текст.
    """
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
