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
    """Определяет допустимое продолжение названия продавца.

    :cvar EXACT: Точное совпадение.
    :cvar WORD_PREFIX: Совпадение по началу слова.
    """

    EXACT = "exact"
    WORD_PREFIX = "word_prefix"


def seller_key(name: str) -> str:
    """Приводит название к ключу для точного сравнения без регистра.

    :param name: Название продавца для сопоставления.
    :returns: Ключ сравнения продавцов.
    """
    value = unicodedata.normalize("NFKC", name).casefold().replace("ё", "е")
    return " ".join(value.split())


@dataclass(frozen=True)
class SellerExclusion:
    """Хранит запись списка исключений.

    :ivar id: Уникальный идентификатор записи.
    :ivar name: Название продавца для сопоставления.
    :ivar match_type: Способ сопоставления имени продавца.
    """

    id: UUID
    name: str
    match_type: SellerMatchType = SellerMatchType.EXACT

    def __post_init__(self) -> None:
        """Проверяет длину названия и нормализует пробелы.

        :raises InvalidInput: Укажите название продавца длиной от 1 до 200 символов.
        """
        name = " ".join(self.name.split())
        if not name or len(name) > SELLER_NAME_LIMIT or "\x00" in name:
            raise InvalidInput("Укажите название продавца длиной от 1 до 200 символов")
        object.__setattr__(self, "name", name)


class SellerExclusions(Protocol):
    """Задаёт операции с общим списком исключённых продавцов."""

    async def list(self) -> list[SellerExclusion]:
        """Возвращает записи в порядке названий.

        :returns: Сохранённые исключения продавцов.
        """
        ...

    async def save(self, entry: SellerExclusion, *, create: bool) -> None:
        """Создаёт или заменяет запись, отклоняя дубли названий.

        :param entry: Правило исключения продавца.
        :param create: Создавать ли отсутствующую запись.
        """
        ...

    async def delete(self, entry_id: UUID) -> None:
        """Удаляет запись или сообщает, что она не найдена.

        :param entry_id: Идентификатор элемента списка.
        """
        ...


@dataclass(frozen=True)
class SellerRules:
    """Хранит нормализованные исключения на время обработки одной заявки.

    :ivar exact: Значения для точного совпадения.
    :ivar word_prefixes: Префиксы слов.
    """

    exact: frozenset[str] = frozenset()
    word_prefixes: frozenset[str] = frozenset()

    @classmethod
    def from_entries(cls, entries: list[SellerExclusion]) -> "SellerRules":
        """Разделяет правила один раз перед проверкой объявлений.

        :param entries: Записи для обработки.
        :returns: Правила исключения продавцов.
        """
        exact: set[str] = set()
        prefixes: set[str] = set()
        for entry in entries:
            target = prefixes if entry.match_type == SellerMatchType.WORD_PREFIX else exact
            target.add(seller_key(entry.name))
        return cls(frozenset(exact), frozenset(prefixes))

    def match(self, listing: CarListing) -> SellerMatchType | None:
        """Сверяет только имя продавца, разрешая продолжение после границы слова.

        :param listing: Карточка объявления.
        :returns: Способ совпадения с правилом, если есть, иначе None.
        """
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


NO_SELLER_EXCLUSIONS = SellerRules()
