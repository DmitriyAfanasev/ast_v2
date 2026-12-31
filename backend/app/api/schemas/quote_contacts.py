"""HTTP-схема контактов лизинг-менеджера для заявки на КП."""

import re
from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints, field_validator

from app.domain.quote_contacts import QuoteContacts


class QuoteContactsFields(BaseModel):
    """Проверяет и нормализует контакты, которые могут попасть в PDF.

    :cvar model_config: Параметры проверки и сериализации модели.
    :ivar manager_name: Имя менеджера.
    :ivar manager_phone: Телефон менеджера.
    :ivar manager_email: Электронная почта менеджера.
    """

    model_config = ConfigDict(extra="forbid", from_attributes=True)

    manager_name: (
        Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)] | None
    ) = None
    manager_phone: (
        Annotated[str, StringConstraints(strip_whitespace=True, max_length=32)] | None
    ) = None
    manager_email: (
        Annotated[str, StringConstraints(strip_whitespace=True, max_length=254)] | None
    ) = None

    @field_validator("manager_name")
    @classmethod
    def validate_name(cls, value: str | None) -> str | None:
        """Принимает необязательное имя для одной строки подписи.

        :param value: Исходное значение для проверки.
        :returns: Проверенное имя, если есть, иначе None.
        :raises ValueError: Укажите имя в одной строке.
        """
        if value and not value.isprintable():
            raise ValueError("Укажите имя в одной строке")
        return value or None

    @field_validator("manager_email")
    @classmethod
    def validate_email(cls, value: str | None) -> str | None:
        """Отклоняет адрес без имени получателя или домена.

        :param value: Исходное значение для проверки.
        :returns: Проверенный адрес, если есть, иначе None.
        :raises ValueError: Укажите корректный email.
        """
        if not value:
            return None
        if not re.fullmatch(
            r"[^\s@<>(),:;\"\[\]\\\x00-\x1f\x7f]+@(?:[A-Za-z0-9-]+\.)+[A-Za-z0-9-]+", value
        ):
            raise ValueError("Укажите корректный email")
        return value

    @field_validator("manager_phone")
    @classmethod
    def validate_phone(cls, value: str | None) -> str | None:
        """Принимает телефон из 7–15 цифр с обычными разделителями.

        :param value: Исходное значение для проверки.
        :returns: Проверенный телефон, если есть, иначе None.
        :raises ValueError: Укажите телефон из 7–15 цифр.
        """
        if not value:
            return None
        if (
            not re.fullmatch(r"\+?[0-9 ().-]+", value)
            or not 7 <= sum(c.isdigit() for c in value) <= 15
        ):
            raise ValueError("Укажите телефон из 7–15 цифр")
        return value

    def to_contacts(self) -> QuoteContacts:
        """Собирает проверенные контакты для сохранения и печати.

        :returns: Контакты для печати в КП.
        """
        return QuoteContacts(
            manager_name=self.manager_name,
            manager_phone=self.manager_phone,
            manager_email=self.manager_email,
        )
