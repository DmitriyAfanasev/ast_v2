"""Разбор явных требований к поколению и проверка данных карточки."""

import re
from functools import lru_cache

from app.domain.generation_catalog import Generation, model_generations
from app.domain.mercedes import normalize_mercedes_request
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.taxonomy import split_model_restyling
from app.domain.vehicle_request import generation_labels

_ROMAN = ("", "I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X")
_NUMBER = re.compile(
    r"(?<!\w)(\d{1,2})(?:[-‑ ]?(?:е|ое|го|й))?\s+поколени\w*"
    r"|\bпоколени\w*\s*[:№]?\s*(\d{1,2})(?!\w)",
    re.I,
)
_ROMAN_LABEL = re.compile(r"(?<![\w-])(VIII|VII|VI|IV|IX|III|II|I|V|X)(?![\w-])")
_OPTIONAL = re.compile(r"\b(?:не|без|кроме|желательно|предпочтительно|возможно)\s*$", re.I)


@lru_cache(maxsize=256)
def _body_codes(entries: tuple[Generation, ...]) -> re.Pattern[str]:
    """Ограничивает поиск кодов кузова известными обозначениями одной модели.

    :param entries: Записи для обработки.
    :returns: Шаблон распознавания.
    """
    codes = [re.escape(code) for entry in entries for code in entry.codes]
    return re.compile(r"(?<!\w)(?:" + "|".join(codes) + r")(?!\w)" if codes else r"(?!)", re.I)


def _codes(text: str, entries: tuple[Generation, ...], *, request: bool) -> set[str]:
    """Собирает индексы кузова, исключая из свободного текста заявки цены и пожелания.

    :param text: Обрабатываемый текст.
    :param entries: Записи для обработки.
    :param request: Обрабатываемый запрос.
    :returns: Уникальные значения из источника.
    """
    codes = set()
    for match in _body_codes(entries).finditer(text):
        before = text[max(0, match.start() - 40) : match.start()]
        if request and _OPTIONAL.search(before):
            continue
        if (
            request
            and match[0].isdigit()
            and not re.search(r"\b(?:кузов\w*|911)\s*$", before, re.I)
        ):
            continue
        codes.add(match[0].upper())
    return codes


def _numbers(text: str, entries: tuple[Generation, ...], *, request: bool) -> set[int]:
    """Сопоставляет явные номера поколений и индексы кузова внутри одной модели.

    :param text: Обрабатываемый текст.
    :param entries: Записи для обработки.
    :param request: Обрабатываемый запрос.
    :returns: Уникальные числовые значения.
    """
    codes = _codes(text, entries, request=request)
    numbers = {entry.number for entry in entries if codes.intersection(entry.codes)}
    for match in _NUMBER.finditer(text):
        if request and _OPTIONAL.search(text[max(0, match.start() - 40) : match.start()]):
            continue
        numbers.add(int(match[1] or match[2]))
    if not request:
        numbers.update(_ROMAN.index(m[1]) for m in _ROMAN_LABEL.finditer(text))
    return numbers


def _requested_code(filters: CarSearchFilters, generation: Generation) -> str | None:
    """Определяет конкретный кузов до отделения индекса от модели и модификации.

    :param filters: Условия поиска автомобиля.
    :param generation: Поколение автомобиля.
    :returns: Код из заявки, если есть, иначе None.
    """
    entries = (generation,)
    codes = _codes(filters.search_request, entries, request=True)
    for value in (filters.model, filters.modification, filters.trim):
        if value:
            codes.update(_codes(value, entries, request=False))
    return codes.pop() if len(codes) == 1 else None


def generation_search_label(filters: CarSearchFilters) -> str:
    """Подставляет в текстовый поиск только явно выбранный кузов или номер поколения.

    :param filters: Условия поиска автомобиля.
    :returns: Название поколения для поиска.
    """
    if filters.generation:
        return filters.body_code or _ROMAN[filters.generation.number]
    return filters.generation_code or ""


def _suffix_number(value: str, entries: tuple[Generation, ...]) -> int | None:
    """Распознаёт отдельный индекс, римский номер или их согласованную комбинацию.

    :param value: Исходное значение для проверки.
    :param entries: Записи для обработки.
    :returns: Найденное числовое значение, если есть, иначе None.
    """
    value = value.strip(" ,()").upper()
    rest = _body_codes(entries).sub("", value)
    rest = _NUMBER.sub("", rest)
    if _ROMAN_LABEL.sub("", rest).strip(" ,()/"):
        return None
    numbers = _numbers(value, entries, request=False)
    return numbers.pop() if len(numbers) == 1 else None


def split_generation(brand: str, model: str) -> tuple[str, Generation | None]:
    """Отделяет от полного имени только известное для этой модели поколение.

    :param brand: Марка автомобиля.
    :param model: Модель автомобиля.
    :returns: Модель и найденное поколение, если оно указано.
    """
    if brand == "Toyota" and re.fullmatch(
        r"(?:Land\s+Cruiser\s+)?Prado\s+(?:J?250)(?:\s+Series)?", model, re.I,
    ):
        model = "Land Cruiser Prado J250"
    if brand == "Mercedes-Benz":
        # Нормализация модели может объединить буквы с индексом, например GLE 167 → GLE167.
        suffix = re.fullmatch(
            r"(.+?)(?:[\s_-]+(?:кузов\s*)?|\s*\(|(?<=[a-z]))(\d{3})\)?", model, re.I
        )
        if suffix:
            family, digits = suffix.groups()
            matches = [
                entry
                for entry in model_generations(brand, family)
                if any(code[1:] == digits for code in entry.codes)
            ]
            if len(matches) == 1:
                return family, matches[0]
    for separator in reversed(list(re.finditer(r"[\s(]+", model))):
        family = model[: separator.start()]
        entries = model_generations(brand, family)
        if entries and (number := _suffix_number(model[separator.end() :], entries)):
            for entry in entries:
                if number == entry.number:
                    return family, entry
    return model, None


def resolve_generation(filters: CarSearchFilters) -> CarSearchFilters:
    """Отделяет однозначное поколение от названия, сохраняя исходные параметры при сомнении.

    :param filters: Условия поиска автомобиля.
    :returns: Условия подбора автомобиля.
    """
    if filters.generation or filters.generation_code:
        return filters
    filters = normalize_mercedes_request(filters)
    brand = filters.brand
    if not brand or not filters.model:
        return filters
    model, restyling = split_model_restyling(filters.model)
    model, generation = split_generation(brand, model)
    entries = model_generations(brand, model)
    if not entries:
        return filters
    numbers = {generation.number} if generation else set()
    updates: dict[str, str | int | None] = {"model": model}
    if restyling and not filters.restyling:
        updates["restyling"] = restyling
    performance_v = (
        brand == "Cadillac" and model == "Escalade"
        and filters.power_hp is not None and filters.power_hp >= 690
    )
    for field in ("modification", "trim"):
        if performance_v and (getattr(filters, field) or "").upper() == "V":
            continue
        value = getattr(filters, field)
        if value and (number := _suffix_number(value, entries)):
            numbers.add(number)
            updates[field] = None
    if filters.search_request:
        text = filters.search_request
        numbers.update(_numbers(text, entries, request=True))
        for mention in re.finditer(rf"(?<!\w){re.escape(model)}[ \t]+", text, re.I):
            before = text[max(0, mention.start() - 40) : mention.start()]
            if not _OPTIONAL.search(before) and (roman := _ROMAN_LABEL.match(text, mention.end())):
                if performance_v and roman[1] == "V":
                    continue
                numbers.add(_ROMAN.index(roman[1]))
    for entry in entries:
        if numbers == {entry.number}:
            return filters.model_copy(update=updates).with_generation(
                entry,
                body_code=_requested_code(filters, entry),
            )
    return filters


def matches_generation(
    listing: CarListing,
    filters: CarSearchFilters,
    *,
    allow_missing: bool = False,
) -> bool:
    """Проверяет поколение по карточке, допуская неполную сводку до загрузки деталей.

    :param listing: Карточка объявления.
    :param filters: Условия поиска автомобиля.
    :param allow_missing: Допускать ли отсутствие данных в краткой карточке.
    :returns: True, если поколение подходит.
    """
    if not filters.generation or not filters.brand or not filters.model:
        return True
    entries = model_generations(filters.brand, filters.model)
    numbers = _numbers("\n".join(generation_labels(listing)), entries, request=False)
    if not numbers:
        return allow_missing
    return numbers == {filters.generation.number}
