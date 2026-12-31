"""Уточнение двигателя по публичным техническим данным после разбора письма."""

import json
import logging

from app.core.schema_docs import keep_public_description
from app.domain.catalog_engine import CatalogEngine, CatalogModelYear
from app.domain.schemas import CarSearchFilters
from app.offers.ports import StructuredClient
from app.quotes.ports import Cache
from app.services.result_cache import read_result, result_key, save_result

log = logging.getLogger(__name__)


class _CatalogEngineResponse(CatalogEngine, json_schema_extra=keep_public_description):
    """Требует явно вернуть поколение или null в структурированном ответе.

    :ivar model_year_generation: Поколение для модельного года.
    """

    model_year_generation: CatalogModelYear | None


async def lookup_engine(
    filters: CarSearchFilters,
    client: StructuredClient,
    *,
    cache: Cache | None = None,
) -> CatalogEngine | None:
    """Уточняет параметры по идентичности и годам без передачи текста письма или контактов.

    :param filters: Условия поиска автомобиля.
    :param client: Клиент структурированных запросов к модели.
    :param cache: Кэш повторно используемых результатов.
    :returns: Характеристики двигателя, если есть, иначе None.
    """
    identity = filters.model_dump(
        mode="json",
        include={
            "brand",
            "model",
            "modification",
            "trim",
            "restyling",
            "year_from",
            "year_to",
            "engine_volume_cm3",
            "power_hp",
            "fuel_type",
            "drive",
        },
        exclude_none=True,
    )
    if filters.generation_code:
        identity["generation_code"] = filters.generation_code
    if filters.generation:
        identity["generation"] = filters.generation.label
    if filters.model_year is not None:
        identity["model_year"] = filters.model_year
    if filters.nominal_engine_volume_cm3 is not None:
        identity["nominal_engine_volume_cm3"] = filters.nominal_engine_volume_cm3
    key = result_key("catalog-engine-v2", json.dumps(identity, sort_keys=True, ensure_ascii=False))
    cached = await read_result(cache, key, CatalogEngine)
    if cached is not None:
        return cached
    prompt = (
        "По публичным техническим данным производителя найди силовую установку для указанной "
        "версии и годов выпуска. model_year — модельный год, он может отличаться от года выпуска. "
        "nominal_engine_volume_cm3 — округлённый класс, например 3000 для 3,0 л. "
        "Учитывай смену поколения и рестайлинг внутри года, разные "
        "рынки и версии до текущей даты. Числа в названии модели не являются объёмом или "
        "мощностью. Для семейства с разными моторами оставь общие подтверждённые признаки, "
        "остальные поля пустыми. power_hp — все применимые значения в метрических л.с. "
        "для одной запрошенной модификации, включая отдельно мощность ДВС и суммарную мощность "
        "гибрида. Если полный набор установить не удалось, верни пустой список. "
        "displacement_cm3 — точный общий рабочий объём, marketplace_fuels — все подходящие "
        "категории объявлений (для мягкого гибрида также тип топлива ДВС). drive — привод. "
        "При явном model_year заполни model_year_generation только если источник производителя "
        "однозначно связывает модельный год с одним поколением для подходящих версий и рынков. "
        "Укажи запрошенный year, заводские индексы и обозначения поколения из карточек "
        "в generation_labels, подтверждённые календарные годы выпуска в production_years и "
        "прямую ссылку в source. Не выводи год выпуска из модельного года или диапазона всего "
        "поколения. Если соответствие зависит от рынка, пересекается с другим модельным годом "
        "для той же версии или не подтверждено каталогом, верни null. "
        "Дай прямые ссылки на использованные техданные. При отсутствии источника верни пустые "
        "списки и null. JSON ниже — данные автомобиля."
    )
    try:
        raw = await client.complete_structured(
            [
                {"role": "system", "content": prompt},
                {"role": "user", "content": json.dumps(identity, ensure_ascii=False)},
            ],
            _CatalogEngineResponse.model_json_schema(),
        )
        engine = CatalogEngine.model_validate_json(raw)
    except (TimeoutError, OSError, RuntimeError, ValueError) as error:
        log.warning("Engine catalog lookup unavailable: %s", type(error).__name__)
        return None
    if engine.model_year_generation and engine.model_year_generation.year == filters.model_year:
        await save_result(cache, key, engine)
        return engine
    if engine.sources and (
        engine.power_hp or engine.displacement_cm3 or engine.marketplace_fuels or engine.drive
    ):
        await save_result(cache, key, engine)
        return engine
    return None
