"""Контакты для коммерческого предложения."""

from dataclasses import dataclass


@dataclass(frozen=True)
class QuoteContacts:
    """Хранит контакты лизинг-менеджера для конкретного КП.

    :ivar manager_phone: Телефон менеджера.
    :ivar manager_email: Электронная почта менеджера.
    :ivar manager_name: Имя менеджера.
    """

    manager_phone: str | None = None
    manager_email: str | None = None
    manager_name: str | None = None

    @property
    def has_values(self) -> bool:
        """Показывает, заполнен ли хотя бы один контакт.

        :returns: True, если есть хотя бы одно значение.
        """
        return bool(self.manager_name or self.manager_phone or self.manager_email)
