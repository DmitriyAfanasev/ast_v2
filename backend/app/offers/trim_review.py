"""Проверка комплектаций перед автоматическим выпуском КП."""

import asyncio
import json
from dataclasses import asdict, dataclass, field
from typing import Protocol, runtime_checkable

from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.trim import (
    TrimRank,
    TrimScope,
    TrimTable,
    known_trim_table,
    trim_key,
    trim_name,
    trim_scope,
)
from app.domain.trim_equipment import (
    TrimEquipment,
    camry_reference,
    has_factory_name,
    matching_options,
    seller_claims_maximum,
)
from app.offers.batch_tasks import gather_batch
from app.offers.diagnostics.report import OfferDiagnostics


def benchmark_identity(listing: CarListing) -> str:
    """Различает двигатели и рынки, не включая время загрузки и данные продавца.

    :param listing: Карточка объявления.
    :returns: Ключ эталона комплектации.
    """
    identity = listing.model_dump(
        mode="json",
        include={"brand", "model", "title", "year", "fuel_type", "engine_volume_cm3", "country"},
    )
    if scope := trim_scope(listing):
        identity["scope"] = asdict(scope)
    return json.dumps(identity, sort_keys=True, ensure_ascii=False)


class TrimCatalog(Protocol):
    """Предоставляет подтверждённые справочником уровни оснащения."""

    async def lookup(self, scopes: list[TrimScope]) -> dict[TrimScope, TrimTable]:
        """Проверяет версии автомобилей по каталогу, пропуская недоступные данные.

        :param scopes: Области поиска в каталоге.
        :returns: Таблицы комплектаций по областям поиска.
        """
        ...

    async def equipment(self, scopes: list[TrimScope]) -> dict[TrimScope, list[TrimEquipment]]:
        """Возвращает наборы штатных опций верхних версий.

        :param scopes: Области поиска в каталоге.
        :returns: Оснащение комплектаций по областям поиска.
        """
        ...


@runtime_checkable
class RequestCatalog(TrimCatalog, Protocol):
    """Изолирует временные страницы разных писем."""

    def for_request(self) -> TrimCatalog:
        """Создаёт каталог с пустым кэшем.

        :returns: Каталог для текущего запроса.
        """
        ...


@dataclass(frozen=True)
class CatalogDetails:
    """Ранги и наборы опций, извлечённые из одной выдачи каталога.

    :ivar tables: Таблицы комплектаций.
    :ivar options: Параметры операции.
    """

    tables: dict[TrimScope, TrimTable]
    options: dict[TrimScope, list[TrimEquipment]]


@runtime_checkable
class CombinedTrimCatalog(TrimCatalog, Protocol):
    """Загружает общие страницы один раз для обоих вариантов сверки."""

    async def details(self, named: list[TrimScope], unnamed: list[TrimScope]) -> CatalogDetails:
        """Возвращает только запрошенные данные каждой группы.

        :param named: Версии с известной комплектацией.
        :param unnamed: Версии без названия комплектации.
        :returns: Характеристики по каталогу.
        """
        ...


@dataclass(frozen=True)
class TrimBenchmark:
    """Хранит веб-ориентир верхнего оснащения для предварительного предложения.

    :ivar equipment: Опции оснащения автомобиля.
    :ivar context: Контекст выполнения операции.
    :ivar sources: Источники данных.
    """

    equipment: TrimEquipment
    context: str
    sources: tuple[str, ...]


@runtime_checkable
class PreliminaryTrimCatalog(TrimCatalog, Protocol):
    """Находит ориентир без обязательного знания рынка конкретного экземпляра."""

    async def benchmark(self, listing: CarListing) -> TrimBenchmark | None:
        """Возвращает ключевые признаки богатого оснащения и публичные источники.

        :param listing: Карточка объявления.
        :returns: Эталон комплектации, если есть, иначе None.
        """
        ...

    async def request_benchmark(self, filters: CarSearchFilters) -> TrimBenchmark | None:
        """Ищет верхний ориентир по письму до получения карточек площадок.

        :param filters: Условия поиска автомобиля.
        :returns: Эталон комплектации, если есть, иначе None.
        """
        ...


@dataclass
class TrimReview:
    """Повторно использует справочники только в пределах одного подбора.

    :ivar catalog: Справочник для проверки данных.
    :ivar tables: Таблицы комплектаций.
    :ivar options: Параметры операции.
    :ivar benchmarks: Ориентиры комплектации.
    :ivar request_benchmark_result: Результат запроса эталона.
    :ivar request_filters: Условия исходной заявки.
    """

    catalog: TrimCatalog | None
    tables: dict[TrimScope, TrimTable] = field(default_factory=dict)
    options: dict[TrimScope, list[TrimEquipment]] = field(default_factory=dict)
    benchmarks: dict[str, TrimBenchmark | None] = field(default_factory=dict)
    request_benchmark_result: TrimBenchmark | None = None
    request_filters: CarSearchFilters | None = None

    def __post_init__(self) -> None:
        """Ограничивает повторное использование страниц текущим подбором."""
        if isinstance(self.catalog, RequestCatalog):
            self.catalog = self.catalog.for_request()

    async def load_request(self, filters: CarSearchFilters) -> None:
        """Загружает один предварительный ориентир, если в заявке просят максимум.

        :param filters: Условия поиска автомобиля.
        """
        if filters.trim_level == "maximum" and isinstance(self.catalog, PreliminaryTrimCatalog):
            self.request_benchmark_result = await self.catalog.request_benchmark(filters)
            self.request_filters = filters

    async def load(self, listings: list[CarListing]) -> None:
        """Загружает один раз все необходимые справочники текущей выборки.

        :param listings: Карточки объявлений для обработки.
        """
        missing, unnamed = self._missing_scopes(listings)
        if missing and unnamed and isinstance(self.catalog, CombinedTrimCatalog):
            details = await self.catalog.details(missing, unnamed)
            self.tables.update(details.tables)
            self.options.update(details.options)
        elif self.catalog:
            if missing:
                self.tables.update(await self.catalog.lookup(missing))
            if unnamed:
                self.options.update(await self.catalog.equipment(unnamed))
        if isinstance(self.catalog, PreliminaryTrimCatalog):
            await self._load_benchmarks(listings, self.catalog)

    def _missing_scopes(
        self,
        listings: list[CarListing],
    ) -> tuple[list[TrimScope], list[TrimScope]]:
        """Отделяет запросы таблиц по названиям от сверки по списку опций.

        :param listings: Карточки объявлений для обработки.
        :returns: Недостающие области поиска по группам.
        """
        missing: list[TrimScope] = []
        unnamed: list[TrimScope] = []
        for listing in listings:
            scope = trim_scope(listing)
            if not scope:
                continue
            if not has_factory_name(listing):
                if (
                    scope not in self.options
                    and not known_trim_table(scope)
                    and scope not in unnamed
                ):
                    unnamed.append(scope)
                continue
            if scope in self.tables:
                continue
            table = known_trim_table(scope)
            if table is not None:
                self.tables[scope] = table
            elif scope not in missing:
                missing.append(scope)
        return missing, unnamed

    def _request_reference(
        self,
        listing: CarListing,
        scope: TrimScope | None,
    ) -> TrimBenchmark | None:
        """Повторно использует ориентир только для того же рынка, года и двигателя.

        :param listing: Карточка объявления.
        :param scope: Область действия операции.
        :returns: Эталон комплектации, если есть, иначе None.
        """
        request = self.request_filters
        if (
            request
            and scope
            and scope.market == "Россия"
            and request.model_year is None
            and request.year_from == request.year_to == listing.year
            and request.fuel_type == listing.fuel_type
            and request.engine_volume_cm3 == listing.engine_volume_cm3
            and request.engine_volume_cm3 is not None
        ):
            return self.request_benchmark_result
        return None

    async def _load_benchmarks(
        self,
        listings: list[CarListing],
        catalog: PreliminaryTrimCatalog,
    ) -> None:
        """Уточняет неизвестные версии с ограничением в два параллельных запроса.

        :param listings: Карточки объявлений для обработки.
        :param catalog: Справочник для проверки данных.
        """
        pending: dict[str, CarListing] = {}
        for listing in listings:
            scope = trim_scope(listing)
            rank = self.tables.get(scope, {}).get(trim_key(trim_name(listing))) if scope else None
            if rank in (TrimRank.MAXIMUM, TrimRank.LOWER):
                continue
            key = benchmark_identity(listing)
            if key in self.benchmarks:
                continue
            if reference := self._request_reference(listing, scope):
                self.benchmarks[key] = reference
            else:
                pending[key] = listing
        slots = asyncio.Semaphore(2)

        async def compare(key: str, car: CarListing) -> None:
            """Ограничивает число одновременно открытых браузеров.

            :param key: Ключ записи.
            :param car: Карточка автомобиля.
            """
            async with slots:
                self.benchmarks[key] = await catalog.benchmark(car)

        await gather_batch(*(compare(key, car) for key, car in pending.items()))

    def _comparison(self, listing: CarListing, scope: TrimScope | None) -> str:
        """Показывает совпавшие признаки одной версии, не подтверждая её по списку опций.

        :param listing: Карточка объявления.
        :param scope: Область действия операции.
        :returns: Сводка сравнения.
        """
        reference = camry_reference(listing, scope)
        versions = [reference] if reference else self.options.get(scope, []) if scope else []
        if not versions:
            return "Для сверки опций недостаточно данных каталога."
        matches, name = max(
            ((matching_options(listing, version), version.name) for version in versions),
            key=lambda item: len(item[0]),
        )
        if not matches:
            return "Совпадения опций с верхней версией не подтверждены."
        return f"С «{name}» совпадают опции — " + ", ".join(matches[:4]) + "."

    def confirmed(self, listing: CarListing, diagnostics: OfferDiagnostics) -> bool:
        """Разрешает КП только для проверенной верхней версии и объясняет остальные решения.

        :param listing: Карточка объявления.
        :param diagnostics: Накопленные результаты и причины отсева.
        :returns: True, если есть подтверждение.
        """
        name = trim_name(listing) if has_factory_name(listing) else ""
        scope = trim_scope(listing)
        table = self.tables.get(scope, {}) if scope else {}
        key = trim_key(name)
        rank = table.get(key, TrimRank.UNKNOWN)
        if rank == TrimRank.MAXIMUM:
            return True
        benchmark = self.benchmarks.get(benchmark_identity(listing))
        if rank != TrimRank.LOWER and benchmark:
            matches = matching_options(listing, benchmark.equipment)
            if len(matches) >= 2 and len(matches) == len(benchmark.equipment.features):
                diagnostics.observe(
                    listing,
                    preliminary_match=True,
                    reason=(
                        f"Предварительно подходит по веб-ориентиру «{benchmark.equipment.name}». "
                        f"{benchmark.context} Совпали ключевые опции: {', '.join(matches)}. "
                        "Максимальность заводского оснащения не подтверждена. Источники: "
                        + ", ".join(benchmark.sources)
                    ),
                )
                return True
        if rank == TrimRank.LOWER:
            reason = f"Комплектация «{name}» ниже максимальной по каталогу."
        elif not name:
            reason = "Заводское название не указано. " + self._comparison(listing, scope)
            reason += " Нужна ручная проверка."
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
        if seller_claims_maximum(listing):
            reason = "Максимальная со слов продавца. " + reason
        diagnostics.observe(listing, reason=reason, manual_review=rank == TrimRank.UNKNOWN)
        return False
