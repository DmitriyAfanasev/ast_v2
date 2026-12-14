"""Уточнение двигателя по публичным техническим данным после разбора письма."""

import json
import logging

from app.domain.catalog_engine import CatalogEngine
from app.domain.schemas import CarSearchFilters
from app.llm.listing_analysis import StructuredClient

log = logging.getLogger(__name__)


async def lookup_engine(
    filters: CarSearchFilters,
    client: StructuredClient,
) -> CatalogEngine | None:
    """Уточняет параметры по идентичности и годам без передачи текста письма или контактов."""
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
    prompt = (
        "По публичным техническим данным производителя найди силовую установку для указанной "
        "версии и годов выпуска. Учитывай смену поколения и рестайлинг внутри года, разные "
        "рынки и версии до текущей даты. Числа в названии модели не являются объёмом или "
        "мощностью. Для семейства с разными моторами оставь общие подтверждённые признаки, "
        "остальные поля пустыми. power_hp — все применимые значения в метрических л.с. "
        "для одной запрошенной модификации, включая отдельно мощность ДВС и суммарную мощность "
        "гибрида. Если полный набор установить не удалось, верни пустой список. "
        "displacement_cm3 — точный общий рабочий объём, marketplace_fuels — все подходящие "
        "категории объявлений (для мягкого гибрида также тип топлива ДВС). drive — привод. "
        "Дай прямые ссылки на использованные техданные. При отсутствии источника верни пустые "
        "списки и null. JSON ниже — данные автомобиля."
    )
    try:
        raw = await client.complete_structured(
            [
                {"role": "system", "content": prompt},
                {"role": "user", "content": json.dumps(identity, ensure_ascii=False)},
            ],
            CatalogEngine.model_json_schema(),
        )
        engine = CatalogEngine.model_validate_json(raw)
    except (TimeoutError, OSError, RuntimeError, ValueError) as error:
        log.warning("Engine catalog lookup unavailable: %s", type(error).__name__)
        return None
    if engine.sources and (
        engine.power_hp or engine.displacement_cm3 or engine.marketplace_fuels or engine.drive
    ):
        return engine
    return None
