"""Правила исключения продавцов из почтового подбора."""

import unicodedata
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from app.domain.errors import InvalidInput
from app.domain.schemas import CarListing

SELLER_NAME_FIELD = "seller_organization"
SELLER_NAME_LIMIT = 200


class SellerMatchType(StrEnum):
    """Определяет допустимое продолжение названия продавца."""

    EXACT = "exact"
    WORD_PREFIX = "word_prefix"


def seller_key(name: str) -> str:
    """Приводит название к ключу для точного сравнения без регистра."""
    value = unicodedata.normalize("NFKC", name).casefold().replace("ё", "е")
    return " ".join(value.split())


@dataclass(frozen=True)
class SellerExclusion:
    """Хранит запись списка исключений."""

    id: UUID
    name: str
    match_type: SellerMatchType = SellerMatchType.EXACT

    def __post_init__(self) -> None:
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

    async def save(self, entry: SellerExclusion, *, create: bool) -> None:
        """Создаёт или заменяет запись, отклоняя дубли названий."""
        ...

    async def delete(self, entry_id: UUID) -> None:
        """Удаляет запись или сообщает, что она не найдена."""
        ...


@dataclass(frozen=True)
class SellerRules:
    """Хранит нормализованные исключения на время обработки одной заявки."""

    exact: frozenset[str] = frozenset()
    word_prefixes: frozenset[str] = frozenset()

    @classmethod
    def from_entries(cls, entries: list[SellerExclusion]) -> "SellerRules":
        """Разделяет правила один раз перед проверкой объявлений."""
        exact: set[str] = set()
        prefixes: set[str] = set()
        for entry in entries:
            target = prefixes if entry.match_type == SellerMatchType.WORD_PREFIX else exact
            target.add(seller_key(entry.name))
        return cls(frozenset(exact), frozenset(prefixes))

    def match(self, listing: CarListing) -> SellerMatchType | None:
        """Сверяет только имя продавца, разрешая продолжение после границы слова."""
        name = listing.extra.get(SELLER_NAME_FIELD)
        if not isinstance(name, str):
            return None
        key = seller_key(name)
        if key in self.exact:
            return SellerMatchType.EXACT
        for prefix in self.word_prefixes:
            if not key.startswith(prefix):
                continue
            following = key[len(prefix) : len(prefix) + 1]
            if not following.isalnum() and following != "_":
                return SellerMatchType.WORD_PREFIX
        return None
