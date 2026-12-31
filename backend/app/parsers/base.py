"""Shared helpers for public vehicle listing markup."""

import json
import re
from collections.abc import Iterator
from html.parser import HTMLParser
from typing import Any

from pydantic import JsonValue


class JsonLdParser(HTMLParser):
    """Собирает JSON-LD блоки из HTML.

    :ivar active: Признак активности.
    :ivar parts: Части сообщения.
    :ivar documents: PDF в порядке позиций заявки.
    """

    def __init__(self) -> None:
        """Начинает сбор блоков без активного script."""
        super().__init__()
        self.active = False
        self.parts: list[str] = []
        self.documents: list[JsonValue] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Запоминает начало блока application/ld+json.

        :param tag: Элемент HTML.
        :param attrs: Атрибуты карточки.
        """
        if tag == "script":
            self.active = (dict(attrs).get("type") or "").lower() == "application/ld+json"
            self.parts = []

    def handle_data(self, data: str) -> None:
        """Накапливает содержимое JSON-LD блока.

        :param data: Входные данные операции.
        """
        if self.active:
            self.parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        """Завершает сбор JSON-LD блока.

        :param tag: Элемент HTML.
        """
        if tag == "script" and self.active:
            self.active = False
            try:
                self.documents.append(json.loads("".join(self.parts)))
            except ValueError:
                pass


def walk_json_objects(value: JsonValue) -> Iterator[dict[str, Any]]:
    """Обходит вложенные JSON-объекты.

    :param value: Исходное значение для проверки.
    :yields: Вложенные записи JSON.
    """
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk_json_objects(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk_json_objects(child)


def mask_contacts(text: str) -> str:
    """Скрывает телефоны и адреса электронной почты в тексте.

    :param text: Обрабатываемый текст.
    :returns: Текст со скрытыми контактами.
    """
    text = re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", "[email скрыт]", text)
    return re.sub(r"(?<!\w)(?:\+?\d[\s().-]*){10,15}(?!\w)", "[телефон скрыт]", text)


def extract_vehicle_facts(text: str) -> dict[str, int | str]:
    """Извлекает годы, пробег и мощность из видимого текста.

    :param text: Обрабатываемый текст.
    :returns: Характеристики автомобиля по названиям.
    """
    facts: dict[str, int | str] = {}
    year = re.search(r",\s*((?:19|20)\d{2}),", text) or re.search(
        r"Год выпуска\s+((?:19|20)\d{2})", text
    )
    mileage = re.search(r"(\d[\d ]*)\s*км\b", text)
    power = re.search(r"(\d+(?:[.,]\d+)?)\s*л\.с\.", text)
    if year:
        facts["year"] = int(year[1])
    if mileage:
        facts["mileage_km"] = int(mileage[1].replace(" ", ""))
    if power:
        facts["power_hp"] = power[1].replace(",", ".")
    # Rounded displayed liters cannot prove exact engine displacement in cm3.
    for token, canonical in {
        "дизель": "diesel",
        "бензин": "petrol",
        "гибрид": "hybrid",
        "электро": "electric",
    }.items():
        if re.search(r"(?<![а-я])" + token + r"(?![а-я])", text.casefold()):
            facts["fuel_type"] = canonical
    for token, canonical in {
        "автомат": "automatic",
        "механик": "manual",
        "вариатор": "cvt",
        "робот": "robot",
    }.items():
        if token in text.casefold():
            facts["transmission"] = canonical
    return facts


LATIN_LOOKALIKES = "ABCEHKMOPTXacekopxy"
CYRILLIC_LOOKALIKES = "АВСЕНКМОРТХасекорху"
TO_CYRILLIC = str.maketrans(LATIN_LOOKALIKES, CYRILLIC_LOOKALIKES)
TO_LATIN = str.maketrans(CYRILLIC_LOOKALIKES, LATIN_LOOKALIKES)


def normalize_equipment_word(match: re.Match[str]) -> str:
    """Исправляет подмены букв в смешанных словах с однозначным алфавитом.

    :param match: Совпадение с шаблоном.
    :returns: Слово для сравнения опций.
    """
    word = match[0]
    if word.isascii() or not re.search("[A-Za-z]", word):
        return word
    has_latin = bool(re.search("[A-Za-z]", word.translate(TO_CYRILLIC)))
    has_cyrillic = not word.translate(TO_LATIN).isascii()
    if has_cyrillic and not has_latin:
        return word.translate(TO_CYRILLIC)
    if has_latin and not has_cyrillic:
        return word.translate(TO_LATIN)
    return word


def extract_seller_equipment(lines: list[str]) -> list[str]:
    """Извлекает только маркированный список после явного заголовка комплектации.

    :param lines: Строки текста в порядке вывода.
    :returns: Опции из текста продавца.
    """
    result: list[str] = []
    in_equipment = False
    for raw in lines:
        line = " ".join(raw.split())
        if not in_equipment:
            if re.fullmatch(
                r"(?:(?:в\s+)?комплектаци[ия](?:\s+[«\"“][^»\"”]{1,80}[»\"”])?"
                r"|(?:ключевые\s+)?опции\s+и\s+оснащение|(?:ключевые|уникальные)\s+опции)\s*:?",
                line.translate(TO_CYRILLIC),
                re.IGNORECASE,
            ):
                in_equipment = True
            continue
        if not line:
            continue
        match = re.match(r"^[◽◻▪▫●•✓✔📌\-–—]+[\ufe0f\s]*(.+)$", line)
        if not match:
            break
        item = mask_contacts(match[1].strip().rstrip(";.").strip())
        if item and len(item) <= 200 and "скрыт]" not in item:
            result.append(re.sub(r"[A-Za-zА-Яа-яЁё]+", normalize_equipment_word, item))
    return list(dict.fromkeys(result))[:60]


_FEATURE_LINE = re.compile(
    r"^(?:(?:адаптивн|активн|спортивн|матричн|светодиодн|цифров|беспроводн|"
    r"многофункциональн|автоматическ|тр[её]хзонн|двухзонн)\w*\s+)?"
    r"(?:панорамн\w* крыша|рулевое колесо|мультируль|круиз[- ]контроль|"
    r"климат[- ]контроль|аудиосистема|сенсорный экран|камер[аы]|фары|"
    r"парктроник\w*|парковочный ассистент|ассистент|проекционный дисплей|"
    r"подогрев\w*|обогрев\w*|вентиляция сидений|массаж сидений|"
    r"электропривод\w*|автодоводчики|бесключевой доступ|пакет памяти|"
    r"система (?:обогрева|контроля|экстренного|passive entry)|"
    r"легкосплавные диски|apple carplay|android auto)\b",
    re.I,
)
_UNCONFIRMED = re.compile(
    r"\b(?:нет|без|не|отсутств\w*|возмож\w*|опциона\w*|доплат\w*|установим|"
    r"по запросу|за доп\w*|под заказ|цена|кредит\w*|руб\w*|скрыт)\b|[₽?@]|https?://",
    re.I,
)


def avito_description_equipment(text: str) -> list[str]:
    """Дополняет маркированные опции явными позициями списка продавца без заголовка.

    :param text: Обрабатываемый текст.
    :returns: Оснащение из описания Авито.
    """
    lines = text.splitlines()
    items = extract_seller_equipment(lines)
    plain = []
    excluded_section = False
    for raw in lines:
        line = " ".join(raw.split()).lstrip("◽◻▪▫●•✓✔✅📌-–—️ ").rstrip(";.")
        if re.fullmatch(r"(?:комплектация|оснащение|опции|установлено)\s*:?", line, re.I):
            excluded_section = False
        elif re.search(
            r"^(?:не входит|отсутствуют|нет в комплектации|можно установить|"
            r"доступно за доплату|опционально|дополнительно за плату|за доплату)\b",
            line, re.I,
        ):
            excluded_section = True
        if excluded_section or len(line) > 100 or not _FEATURE_LINE.match(line):
            continue
        if not _UNCONFIRMED.search(line) and mask_contacts(line) == line:
            plain.append(line)
    if len(plain) >= 2:
        items.extend(plain)
    return list(dict.fromkeys(items))[:60]
