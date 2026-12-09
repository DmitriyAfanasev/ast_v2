"""Контакты для коммерческого предложения."""

from dataclasses import dataclass


@dataclass(frozen=True)
class QuoteContacts:
    """Хранит контакты лизинг-менеджера для конкретного КП."""

    manager_phone: str | None = None
    manager_email: str | None = None
    manager_name: str | None = None

    @property
    def has_values(self) -> bool:
        """Показывает, заполнен ли хотя бы один контакт."""
        return bool(self.manager_name or self.manager_phone or self.manager_email)
