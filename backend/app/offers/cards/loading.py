"""Контракт загрузки карточки и отказа по условиям подбора."""

import asyncio
from dataclasses import dataclass
from typing import Protocol

from app.domain.schemas import CarListing
from app.offers.search.contracts import Provider


@dataclass(frozen=True)
class ExcludedDetail:
    """Передаёт причину отсева отдельно от технического сбоя загрузки.

    :ivar reason: Причина принятого решения.
    """

    reason: str


class LoadDetail(Protocol):
    """Получает проверенную карточку, явный отказ или отсутствие данных."""

    async def __call__(
        self,
        provider: Provider,
        listing: CarListing,
        semaphore: asyncio.Semaphore,
        *,
        fresh_only: bool = False,
    ) -> CarListing | ExcludedDetail | None:
        """При повторной проверке исключает данные из предыдущей выдачи.

        :param provider: Клиент площадки объявлений.
        :param listing: Карточка объявления.
        :param semaphore: Ограничитель числа одновременных запросов.
        :param fresh_only: Использовать ли только свежие данные.
        :returns: Карточка, причина исключения или None при отсутствии данных.
        """
        ...
