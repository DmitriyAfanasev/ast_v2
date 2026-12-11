"""Проверки правил нормализации полей профиля."""

import pytest
from app.accounts.profile_fields import normalize_max_contact, normalize_phone, normalize_telegram
from app.domain.errors import InvalidInput


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("9991234567", "+79991234567"),
        ("7 999 123 45 67", "+79991234567"),
        ("+7 (999) 123-45-67", "+79991234567"),
        ("+375 (29) 123-45-67", "+375291234567"),
    ],
)
def test_phone_accepts_common_forms(
    value: str,
    expected: str,
) -> None:
    """Записывает местные и международные номера в одинаковой форме."""
    assert normalize_phone(value) == expected


@pytest.mark.parametrize("value", ["++79991234567", "+7 (999 123-45-67", "+7999123", "123", "+0123456789"])
def test_phone_rejects_malformed_numbers(
    value: str,
) -> None:
    """Отклоняет неверный синтаксис, код или длину номера."""
    with pytest.raises(InvalidInput):
        normalize_phone(value)


def test_messenger_accepts_only_usernames() -> None:
    """Сохраняет регистр имени и отклоняет ссылки и произвольный текст."""
    assert normalize_telegram("Ivan_Petrov") == "@Ivan_Petrov"
    assert normalize_max_contact("@Ivan_Petrov") == "@Ivan_Petrov"
    for value in ("https://t.me/ivan_petrov", "t.me/+PrivateInvite", "@Иванов"):
        with pytest.raises(InvalidInput):
            normalize_telegram(value)
    for value in ("https://max.ru/ivan_petrov", "max.ru/u/opaqueCode", "@Иванов"):
        with pytest.raises(InvalidInput):
            normalize_max_contact(value)
