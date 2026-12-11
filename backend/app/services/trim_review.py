"""Проверка комплектаций перед автоматическим выпуском КП."""

from dataclasses import dataclass, field
from typing import Protocol

from app.domain.schemas import CarListing
from app.domain.trim import (
    TrimRank,
    TrimScope,
    TrimTable,
    known_trim_table,
    trim_key,
    trim_name,
    trim_scope,
)
from app.services.offer_diagnostics import OfferDiagnostics


class TrimCatalog(Protocol):
    """Предоставляет подтверждённые справочником уровни оснащения."""

    async def lookup(
        self,
        scopes: list[TrimScope],
    ) -> dict[TrimScope, TrimTable]:
        """Проверяет версии автомобилей по каталогу, пропуская недоступные данные."""
        ...


@dataclass
class TrimReview:
    """Повторно использует справочники только в пределах одного подбора."""

    catalog: TrimCatalog | None
    tables: dict[TrimScope, TrimTable] = field(default_factory=dict)

    async def load(
        self,
        listings: list[CarListing],
    ) -> None:
        """Загружает один раз все необходимые справочники текущей выборки."""
        missing = []
        for listing in listings:
            scope = trim_scope(listing)
            if not scope or not trim_name(listing) or scope in self.tables:
                continue
            table = known_trim_table(scope)
            self.tables[scope] = table or {}
            if table is None:
                missing.append(scope)
        if missing and self.catalog:
            self.tables.update(await self.catalog.lookup(missing))

    def confirmed(
        self,
        listing: CarListing,
        diagnostics: OfferDiagnostics,
    ) -> bool:
        """Разрешает КП только для проверенной верхней версии и объясняет остальные решения."""
        name = trim_name(listing)
        scope = trim_scope(listing)
        table = self.tables.get(scope, {}) if scope else {}
        key = trim_key(name)
        rank = table.get(key, TrimRank.UNKNOWN)
        if rank == TrimRank.MAXIMUM:
            return True
        if rank == TrimRank.LOWER:
            reason = f"Комплектация «{name}» ниже максимальной по каталогу."
        elif not name:
            reason = "Нужна ручная проверка. В карточке не указана комплектация."
        elif not scope:
            reason = (
                f"Нужна ручная проверка «{name}». Недостаточно данных о рынке, "
                "поколении, годе или двигателе."
            )
        elif key in table and known_trim_table(scope):
            reason = (
                f"Нужна ручная проверка «{name}». По Дрому спортивная версия "
                "предмаксимальная, максимальная для 2.0 Hybrid — HG Premium."
            )
        else:
            reason = f"Нужна ручная проверка «{name}». Каталог не подтвердил максимальный уровень."
        diagnostics.observe(listing, reason=reason, manual_review=rank == TrimRank.UNKNOWN)
        return False
