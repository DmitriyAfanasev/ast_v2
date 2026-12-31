"""Разбор письма с повторным использованием параметров одной машины."""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime

from app.domain.catalog_engine import CatalogEngine
from app.domain.mail_thread import EmailSearchRequest
from app.domain.request_fallbacks import restore_listing_reference, restore_request_color_and_year
from app.domain.schemas import CarSearchFilters
from app.domain.vehicle_request import normalize_search_constraints
from app.offers.search.contracts import OfferPreparationError
from app.offers.search.mileage import NEW_CAR_MAX_MILEAGE_KM, apply_mileage_default

log = logging.getLogger(__name__)
type RequestText = str | EmailSearchRequest


@dataclass(frozen=True)
class ExtractVehicleRequests:
    """Сохраняет параметры до уточнения двигателя и восстанавливает текст только в памяти.

    :ivar read: Чтение сохранённых данных.
    :ivar save: Сохранение результата.
    :ivar extract: Извлечение параметров заявки.
    :ivar extract_many: Пакетное извлечение данных.
    :ivar resolve_model: Уточнение модели автомобиля.
    :ivar engine: Поиск справочных данных о двигателе.
    """

    read: Callable[[str], Awaitable[CarSearchFilters | None]]
    save: Callable[[str, CarSearchFilters], Awaitable[None]]
    extract: Callable[[RequestText], Awaitable[CarSearchFilters]]
    extract_many: Callable[[EmailSearchRequest], Awaitable[list[CarSearchFilters | None]]]
    resolve_model: Callable[[CarSearchFilters], CarSearchFilters]
    engine: Callable[[CarSearchFilters], Awaitable[CatalogEngine | None]]

    async def cached(self, original: str) -> CarSearchFilters | None:
        """Восстанавливает только полноценную заявку с указанными маркой и моделью.

        :param original: Исходные данные до преобразования.
        :returns: Сохранённые условия поиска, если есть, иначе None.
        """
        filters = await self.read(original)
        if filters is None or not filters.brand or not filters.model:
            return None
        filters.search_request = original
        normalize_search_constraints(filters)
        return filters

    async def many(self, text: EmailSearchRequest) -> list[CarSearchFilters | None]:
        """Сохраняет порядок позиций и кэширует только однозначную одиночную заявку.

        :param text: Заявка на подбор из переписки.
        :returns: Условия поиска по позициям заявки или None для нераспознанных позиций.
        :raises OfferPreparationError: Не удалось извлечь параметры автомобиля из письма.
        """
        original = text.current().as_text()
        cached = await self.cached(original)
        if cached is not None:
            return [cached]
        try:
            requests = await self.extract_many(text)
        except (ValueError, RuntimeError, OSError) as exc:
            raise OfferPreparationError(
                "Не удалось извлечь параметры автомобиля из письма."
            ) from exc
        if len(requests) == 1 and requests[0] is not None:
            await self.save(original, requests[0])
        return requests

    async def single(self, text: RequestText) -> CarSearchFilters:
        """Извлекает ровно одну машину и не сохраняет текст письма в кэше.

        :param text: Обрабатываемый текст.
        :returns: Условия подбора автомобиля.
        """
        original = text.current().as_text() if isinstance(text, EmailSearchRequest) else text
        cached = await self.cached(original)
        if cached is not None:
            return cached
        filters = await self.extract(text)
        await self.save(original, filters)
        filters.search_request = original
        return filters

    async def filters(self, text: RequestText | CarSearchFilters) -> CarSearchFilters:
        """Дополняет заявку ограничениями из текста и каталогом двигателя.

        :param text: Обрабатываемый текст.
        :returns: Условия подбора автомобиля.
        :raises OfferPreparationError: Не удалось извлечь параметры автомобиля из письма.
        """
        try:
            filters = text if isinstance(text, CarSearchFilters) else await self.single(text)
        except (ValueError, RuntimeError, OSError) as exc:
            raise OfferPreparationError(
                "Не удалось извлечь параметры автомобиля из письма."
            ) from exc
        filters = restore_listing_reference(filters, NEW_CAR_MAX_MILEAGE_KM)
        filters = apply_mileage_default(self.resolve_model(filters))
        filters = restore_request_color_and_year(filters, datetime.now().year)
        log.info(
            "Offer request parsed: brand=%s model=%s modification=%s trim=%s "
            "trim_level=%s year_from=%s year_to=%s",
            filters.brand,
            filters.model,
            filters.modification,
            filters.trim,
            filters.trim_level,
            filters.year_from,
            filters.year_to,
        )
        return filters.with_catalog_engine(await self.engine(filters))
