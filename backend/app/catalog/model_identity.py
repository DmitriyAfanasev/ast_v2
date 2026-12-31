"""Уточнение названия модели по общему набору имён для площадок."""

import re
from collections.abc import Iterator
from functools import lru_cache

from app.catalog.auto_ru_catalog import AUTO_RU_MODELS
from app.catalog.drom_catalog import DROM_MODELS
from app.domain.generations import resolve_generation, split_generation
from app.domain.mercedes import s_class_listing_family
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.taxonomy import model_comparison_key
from app.domain.vehicle_request import generation_labels


def _catalog_names() -> dict[str, dict[str, str]]:
    """Индексирует имена внутри марки, оставляя выбор URL конкретной площадке.

    :returns: Названия моделей по маркам.
    """
    names: dict[str, dict[str, str]] = {}
    for brand, model in AUTO_RU_MODELS | DROM_MODELS:
        names.setdefault(brand, {}).setdefault(model_comparison_key(brand, model), model)
    return names


_NAMES = _catalog_names()


def separate_model_trim(filters: CarSearchFilters) -> None:
    """Разделяет «модель / комплектация» в распознанной заявке, сохраняя явные поля.

    :param filters: Условия поиска автомобиля.
    """
    brand, combined = filters.brand, filters.model
    if not brand or not combined or combined.count("/") != 1:
        return
    model, suffix = (part.strip() for part in combined.split("/"))
    if not model or not any(char.isalpha() for char in suffix) or len(suffix) > 100:
        return
    names = _NAMES.get(brand, {})
    # Косая черта бывает частью заводского имени или разделяет две допустимые модели.
    if any(model_comparison_key(brand, part) in names for part in (combined, suffix)):
        return
    filters.model = model
    if not filters.trim and suffix.casefold() != (filters.modification or "").casefold():
        filters.trim = suffix


def catalog_models() -> Iterator[tuple[str, str]]:
    """Перечисляет пары марки и модели без повторов из-за разного написания.

    :yields: Пары марки и модели.
    """
    for brand, names in _NAMES.items():
        for model in names.values():
            yield brand, model


def _catalog_slugs() -> dict[tuple[str, str, str], str]:
    """Сопоставляет код из URL с моделью, если у страницы нет нескольких названий.

    :returns: Обозначения моделей в адресах каталога.
    """
    slugs: dict[tuple[str, str, str], str] = {}
    for source, catalog in (("auto_ru", AUTO_RU_MODELS), ("drom", DROM_MODELS)):
        for (brand, name), path in catalog.items():
            slug = model_comparison_key(brand, path.split("/")[1])
            if slug in _NAMES[brand] or brand in {"Ferrari", "Lexus"}:
                continue
            key = source, brand, slug
            slugs[key] = name if slugs.get(key, name) == name else ""
    return {key: name for key, name in slugs.items() if name}


_SLUGS = _catalog_slugs()


def _model_families() -> dict[tuple[str, str], set[str]]:
    """Связывает полные имена с их префиксами по границам слов, включая Pro Max.

    :returns: Варианты названий по семействам.
    """
    families: dict[tuple[str, str], set[str]] = {}
    for brand, names in _NAMES.items():
        for key, name in names.items():
            tokens = re.sub(r"(?<=\d)(?=[xXlL]$)", " ", name).split()
            for end in range(1, len(tokens)):
                base = model_comparison_key(brand, " ".join(tokens[:end]))
                if base != key:
                    families.setdefault((brand, base), set()).add(key)
    return families


_FAMILIES = _model_families()
_VARIANTS = {
    (brand, key)
    for (brand, base), keys in _FAMILIES.items()
    if base in _NAMES[brand]
    for key in keys
}


def is_catalog_variant(brand: str | None, model: str | None) -> bool:
    """Проверяет, что запрос уже указывает конкретную версию семейства.

    :param brand: Марка автомобиля.
    :param model: Модель автомобиля.
    :returns: True, если вариант найден в каталоге.
    """
    return bool(brand and model and (brand, model_comparison_key(brand, model)) in _VARIANTS)


def variant_key(brand: str, model: str, suffix: str) -> str | None:
    """Возвращает ключ только для зарегистрированного продолжения модели данной марки.

    :param brand: Марка автомобиля.
    :param model: Модель автомобиля.
    :param suffix: Окончание имени.
    :returns: Ключ модификации, если есть, иначе None.
    """
    base = model_comparison_key(brand, model)
    combined = model_comparison_key(brand, f"{model} {suffix}")
    return combined if combined in _FAMILIES.get((brand, base), ()) else None


@lru_cache(maxsize=1024)
def _variant_pattern(brand: str, base: str) -> re.Pattern[str]:
    """Ставит длинные названия первыми, чтобы Pro не перекрывал Pro Max.

    :param brand: Марка автомобиля.
    :param base: Исходное значение для расчёта.
    :returns: Шаблон распознавания.
    """
    versions = _FAMILIES[brand, base]
    expressions = []
    for key in sorted(versions, key=len, reverse=True):
        name = _NAMES[brand][key]
        words = re.split(r"[\s_-]+|(?<=\d)(?=[xXlL]$)", name)
        pattern = r"[ \t_‑–-]*".join(re.escape(word) for word in words)
        expressions.append(pattern)
    if brand == "Mercedes-Benz" and base == "gls":
        expressions.append(r"Maybach[\s-]*GLS|GLS[\s-]*Maybach")
    if brand == "Mercedes-Benz" and base == "s":
        expressions.append(r"Maybach[\s-]*S(?:[\s-]*Class)?|S[\s-]*Class[\s-]*Maybach")
    return re.compile(r"(?<!\w)(?:" + "|".join(expressions) + r")(?!\w)", re.I)


def _explicit_variant(brand: str, base: str, text: str) -> str | None:
    """Уточняет семейство только при однозначном упоминании версии в тексте.

    :param brand: Марка автомобиля.
    :param base: Исходное значение для расчёта.
    :param text: Обрабатываемый текст.
    :returns: Явно указанная модификация, если есть, иначе None.
    """
    if not text or (brand, base) not in _FAMILIES:
        return None
    if brand == "Toyota" and base == "landcruiser":
        text = re.sub(
            r"\b(?:LC|ЛК|л[еа]нд\s*крузер)[ -]*300\b", "Land Cruiser 300", text, flags=re.I
        )
    if brand == "Volkswagen":
        text = re.sub(r"\b(?:terramont|террамонт|терамонт)", "Teramont", text, flags=re.I)
    if brand == "Chery":
        text = re.sub(r"\bтигг?о", "Tiggo", text, flags=re.I)
    if brand == "Voyah":
        text = re.sub(r"\b(?:free|фри)\s*(?:\+|плюс\b)", "Free Plus", text, flags=re.I)
    if brand == "Mercedes-Benz":
        text = re.sub(r"\bмайбах\b", "Maybach", text, flags=re.I)
    if brand in {"Mercedes-Benz", "Porsche"}:
        text = re.sub(r"\b(?:купе|coupé)\b", "Coupe", text, flags=re.I)
    if brand == "Land Rover":
        text = re.sub(r"\bре[йи]?ндж\s*ровер\s*спорт\b", "Range Rover Sport", text, flags=re.I)
    text = re.sub(r"\bпро\b", "Pro", text, flags=re.I)
    text = re.sub(r"\bмакс\b", "Max", text, flags=re.I)
    text = re.sub(r"\b(?:х|икс)\b", "X", text, flags=re.I)
    variants = set()
    for match in _variant_pattern(brand, base).finditer(text):
        before = text[max(0, match.start() - 50) : match.start()]
        if re.search(r"\b(?:не|кроме|без|исключая|или|либо|желательно)\s*$", before, re.I):
            continue
        after = text[match.end() : match.end() + 40]
        if re.match(r"\s+(?:или|либо|не нужен|не нужна|не брать)\b", after, re.I):
            continue
        if brand == "Toyota" and match[0].endswith("300") and _NUMERIC_UNIT.match(after):
            continue
        # M Sport и R-Line обозначают пакеты оснащения.
        if brand == "BMW" and re.match(r"[\s-]*sport\b", after, re.I):
            continue
        if re.match(r"[\s-]*line\b", after, re.I):
            continue
        variants.add(model_comparison_key(brand, match[0]))
    return variants.pop() if len(variants) == 1 else None


def resolve_catalog_model(filters: CarSearchFilters) -> CarSearchFilters:
    """Уточняет модель до поиска, сохраняя исходные фильтры и отдельные условия по мотору.

    :param filters: Условия поиска автомобиля.
    :returns: Условия подбора автомобиля.
    """
    return _resolve_variant(resolve_generation(filters))


def _resolve_variant(filters: CarSearchFilters) -> CarSearchFilters:
    """Выбирает вариант семейства до привязки выпусков к окончательной модели.

    :param filters: Условия поиска автомобиля.
    :returns: Условия подбора автомобиля.
    """
    brand, model = filters.brand, filters.model
    if not brand or not model or brand in {"Lexus", "Ferrari"}:
        return filters
    base = model_comparison_key(brand, model)
    names = _NAMES.get(brand, {})
    if (brand, base) not in _FAMILIES and (brand, base) not in _VARIANTS:
        return filters
    stated = _explicit_variant(brand, base, filters.search_request)
    fields = {"modification": filters.modification, "trim": filters.trim}
    candidates = {
        field: key
        for field, value in fields.items()
        if value and (key := variant_key(brand, model, value))
    }
    if filters.modification and filters.trim:
        suffix = f"{filters.modification} {filters.trim}"
        if combined := variant_key(brand, model, suffix):
            candidates = dict.fromkeys(fields, combined)
    if len(set(candidates.values())) == 1:
        candidate = next(iter(candidates.values()))
        if not stated or candidate in _FAMILIES.get((brand, stated), ()):
            stated = candidate
    key = stated or base
    if key not in names:
        return filters
    updates: dict[str, str | None] = {}
    if names[key] != model:
        updates["model"] = names[key]
    for field, candidate in candidates.items():
        if candidate == key:
            updates[field] = None
    result = filters.model_copy(update=updates) if updates else filters
    if key != base:
        # У версии могут быть собственные коды и выпуски, например GLE Coupe C167.
        return resolve_generation(result.with_generation(None))
    return result


_NUMERIC_UNIT = re.compile(r"\s*(?:л\.?\s*с\b|кВт\b|км\b|тыс|руб|₽|hp\b|\d{3}\b)", re.I)
_LC_SERIES = re.compile(
    r"(?<!\w)(?:land[\s_-]*cruiser|л[еа]нд[\s_-]*крузер|lc|лк)[\s_-]*(?P<model>\d{2,3})\b"
    r"|(?<!\w)(?P<series>\d{2,3})\s+series\b"
    r"|(?<!\w)(?:J|FJA|VJA|GRJ|VJH)(?P<code>\d{3})W?\b",
    re.I,
)


def matches_land_cruiser_300(
    listing: CarListing, wanted: str, *, allow_missing: bool = False
) -> bool | None:
    """Проверяет серию LC300 по данным машины, допуская неполную сводку до чтения карточки.

    :param listing: Карточка объявления.
    :param wanted: Требуемое значение.
    :param allow_missing: Допускать ли отсутствие данных в краткой карточке.
    :returns: Признак совпадения или None, если правило неприменимо.
    """
    if listing.brand != "Toyota" or model_comparison_key("Toyota", wanted) != "landcruiser300":
        return None
    model = model_comparison_key("Toyota", listing.model)
    if model not in {"landcruiser", "landcruiser300"}:
        return False
    series = {"300"} if model == "landcruiser300" else set()
    attributes = listing.extra.get("attributes")
    if isinstance(attributes, dict):
        for key in ("Поколение", "Код кузова"):
            value = str(attributes.get(key, "")).strip()
            # Нумерация поколений относится только к каталогу Land Cruiser на Дроме.
            if (
                listing.source == "drom"
                and key == "Поколение"
                and re.fullmatch(r"12(?:[- ]?е)?(?:\s+поколение)?", value, re.I)
            ):
                series.add("300")
            elif re.fullmatch(r"\d{2,3}", value):
                series.add(value)
    for label in generation_labels(listing):
        if re.search(r"\b(?:prado|прадо)\b", label, re.I):
            return False
        for match in _LC_SERIES.finditer(label):
            if match["model"] and _NUMERIC_UNIT.match(label, match.end()):
                continue
            series.add(match["model"] or match["series"] or match["code"])
    return series == {"300"} if series else allow_missing


def avito_escalade_v(filters: CarSearchFilters) -> bool:
    """Отличает мощную версию Авито от обычного Escalade пятого поколения.

    :param filters: Условия поиска автомобиля.
    :returns: True, если распознана версия Escalade V.
    """
    return (
        filters.brand == "Cadillac"
        and filters.model == "Escalade"
        and filters.power_hp is not None
        and filters.power_hp >= 690
        and (not filters.generation or filters.generation.number == 5)
    )


def catalog_listing_model(listing: CarListing) -> str:
    """Уточняет модель из URL семейства по заголовку самой карточки.

    :param listing: Карточка объявления.
    :returns: Обозначение модели для каталога.
    """
    brand = listing.brand
    name, _ = split_generation(brand, listing.model)
    if brand == "Mercedes-Benz":
        name = s_class_listing_family(name)
    slug = model_comparison_key(brand, name)
    model = _SLUGS.get((listing.source, brand, slug), name)
    base = model_comparison_key(brand, model)
    if brand == "Lexus" and base == "lm":
        attrs = listing.extra.get("attributes")
        modification = attrs.get("Модификация") if isinstance(attrs, dict) else None
        if isinstance(modification, str) and (
            badge := re.match(r"^(?:Lexus\s+)?LM[\s-]*(\d{3}h?)(?![\w+])", modification, re.I)
        ):
            return f"LM{badge[1].lower()}"
    if (
        brand == "Voyah"
        and base == "free"
        and (
            re.search(r"\bFree\s*\+", listing.title, re.I)
            or (
                listing.source == "auto_ru"
                and re.search(r"\bFree\s+I\s+Рестайлинг\s+2\b", listing.title, re.I)
            )
        )
    ):
        return "Free Plus"
    if (
        brand == "Mercedes-Benz"
        and base in {"gls", "s"}
        and re.search(
            r"\b(?:Maybach|Майбах)\b",
            listing.title,
            re.I,
        )
    ):
        return "Maybach GLS" if base == "gls" else "Maybach S-Class"
    stated = _explicit_variant(brand, base, listing.title)
    return _NAMES[brand].get(stated, model) if stated else model
