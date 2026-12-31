"""Единая проверка адреса для почтового входа и подключения чата."""

import re

from app.core.security import normalize_email


class InvalidAddress(ValueError):
    """Адрес не подходит для отправки кода или ссылки."""


def verification_address(value: str) -> str:
    """Нормализует один SMTP-адрес, отклоняя имена и управляющие символы."""
    if len(value) > 254:
        raise InvalidAddress("Укажите корректный email")
    value = normalize_email(value)
    local, _, domain = value.partition("@")
    atom = r"[a-z0-9!#$%&'*+/=?^_`{|}~-]+"
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if (
        len(local) > 64
        or not re.fullmatch(rf"{atom}(?:\.{atom})*", local)
        or not re.fullmatch(rf"{label}(?:\.{label})+", domain)
    ):
        raise InvalidAddress("Укажите корректный email")
    return value
