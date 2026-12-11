"""Правила исключения продавцов из почтового подбора."""

import unicodedata
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from app.domain.errors import InvalidInput
from app.domain.schemas import CarListing

SELLER_NAME_FIELD = "seller_organization"
SELLER_NAME_LIMIT = 200


def seller_key(
    name: str,
) -> str:
    """Приводит название к ключу для точного сравнения без регистра."""
    value = unicodedata.normalize("NFKC", name).casefold().replace("ё", "е")
    return " ".join(value.split())


@dataclass(frozen=True)
class SellerExclusion:
    """Хранит запись списка исключений."""

    id: UUID
    name: str

    def __post_init__(
        self,
    ) -> None:
        """Проверяет длину названия и нормализует пробелы."""
        name = " ".join(self.name.split())
        if not name or len(name) > SELLER_NAME_LIMIT or "\x00" in name:
            raise InvalidInput("Укажите название продавца длиной от 1 до 200 символов")
        object.__setattr__(self, "name", name)


class SellerExclusions(Protocol):
    """Задаёт операции с общим списком исключённых продавцов."""

    async def list(self) -> list[SellerExclusion]:
        """Возвращает записи в порядке названий."""
        ...

    async def save(
        self,
        entry: SellerExclusion,
        *,
        create: bool,
    ) -> None:
        """Создаёт или заменяет запись, отклоняя дубли названий."""
        ...

    async def delete(
        self,
        entry_id: UUID,
    ) -> None:
        """Удаляет запись или сообщает, что она не найдена."""
        ...


def is_excluded_seller(
    listing: CarListing,
    excluded_sellers: frozenset[str],
) -> bool:
    """Проверяет только название продавца, извлечённое из карточки."""
    name = listing.extra.get(SELLER_NAME_FIELD)
    return isinstance(name, str) and seller_key(name) in excluded_sellers
