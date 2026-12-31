"""Проверка и нормализация данных профиля."""

import re
import unicodedata
from re import Pattern

from app.domain.errors import InvalidInput

_PHONE_CHARS = re.compile(r"\+?[0-9 .()\-\u00a0\u202f]+")
_TELEGRAM_NAME = re.compile(r"[a-z][a-z0-9_]{2,30}[a-z0-9]", re.IGNORECASE | re.ASCII)
_MAX_NAME = re.compile(r"[a-z][a-z0-9_]{2,63}", re.IGNORECASE | re.ASCII)


def normalize_name(value: str | None) -> str | None:
    """Сохраняет буквы, составные имена и фамилии; цифры отклоняет.

    :param value: Исходное значение для проверки.
    :returns: Нормализованное имя, если есть, иначе None.
    :raises InvalidInput: Допустимы буквы, пробелы, дефисы и апострофы.
    """
    if not value:
        return None
    name = " ".join(unicodedata.normalize("NFC", value).split())
    if not any(char.isalpha() for char in name) or any(
        not (char.isalpha() or char in " -‐‑'’" or unicodedata.category(char).startswith("M"))
        for char in name
    ):
        raise InvalidInput("Допустимы буквы, пробелы, дефисы и апострофы")
    return name


def normalize_phone(value: str | None) -> str | None:
    """Возвращает номер в виде +цифры; для российского номера добавляет код +7.

    :param value: Исходное значение для проверки.
    :returns: Нормализованный телефон, если есть, иначе None.
    :raises InvalidInput: Входные данные не прошли проверку.
    """
    if not value:
        return None
    error = "Введите номер в формате +7 (999) 123-45-67 или с международным кодом"
    if not _PHONE_CHARS.fullmatch(value) or re.search(r"[()]", re.sub(r"\([0-9]+\)", "", value)):
        raise InvalidInput(error)
    digits = re.sub(r"[^0-9]", "", value)
    if not value.startswith("+"):
        if len(digits) == 10:
            digits = f"7{digits}"
        elif len(digits) == 11 and digits.startswith(("7", "8")):
            digits = f"7{digits[1:]}"
        else:
            raise InvalidInput(error)
    if not re.fullmatch(r"[1-9][0-9]{7,14}", digits) or (
        digits.startswith("7") and len(digits) != 11
    ):
        raise InvalidInput(error)
    return f"+{digits}"


def _normalize_username(value: str | None, pattern: Pattern[str]) -> str | None:
    """Проверяет имя пользователя и добавляет @ при необходимости.

    :param value: Исходное значение для проверки.
    :param pattern: Шаблон сопоставления.
    :returns: Имя пользователя без оформления, если есть, иначе None.
    :raises InvalidInput: Некорректное имя пользователя.
    """
    if not value:
        return None
    name = value.removeprefix("@")
    if not pattern.fullmatch(name):
        raise InvalidInput("Некорректное имя пользователя")
    return f"@{name}"


def normalize_telegram(value: str | None) -> str | None:
    """Приводит имя пользователя Telegram к виду @username.

    :param value: Исходное значение для проверки.
    :returns: Контакт Telegram, если есть, иначе None.
    """
    return _normalize_username(value, _TELEGRAM_NAME)


def normalize_max_contact(value: str | None) -> str | None:
    """Приводит имя пользователя MAX к виду @username.

    :param value: Исходное значение для проверки.
    :returns: Контакт MAX, если есть, иначе None.
    """
    return _normalize_username(value, _MAX_NAME)
