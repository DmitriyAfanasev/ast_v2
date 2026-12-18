"""Ключи и типизированное чтение необязательного кэша результатов модели."""

import json
import logging
from dataclasses import dataclass
from hashlib import sha256

from pydantic import BaseModel, ValidationError

from app.domain.schemas import CarSearchFilters
from app.quotes.ports import Cache

log = logging.getLogger(__name__)
RESULT_TTL_SECONDS = 7 * 24 * 60 * 60


def result_key(namespace: str, payload: str) -> str:
    """Версионирует назначение и скрывает входные данные за SHA-256."""
    return namespace + ":" + sha256(payload.encode()).hexdigest()


async def read_result[Model: BaseModel](
    cache: Cache | None,
    key: str,
    model: type[Model],
) -> Model | None:
    """Проверяет сохранённый результат по модели, повреждение считает промахом."""
    if cache is None:
        return None
    raw = await cache.get(key)
    if raw is None:
        return None
    try:
        result = model.model_validate_json(raw)
    except (ValidationError, ValueError):
        log.warning("Повреждённая запись кэша: namespace=%s", key.split(":", 1)[0])
        return None
    log.info("Результат взят из кэша: namespace=%s", key.split(":", 1)[0])
    return result


async def save_result(cache: Cache | None, key: str, result: BaseModel) -> None:
    """Записывает проверенный результат на семь дней."""
    if cache is not None:
        await cache.set(key, result.model_dump_json().encode(), RESULT_TTL_SECONDS)


async def save_request(cache: Cache | None, key: str, filters: CarSearchFilters) -> None:
    """Сохраняет условия до обогащения каталогом, включая скрытые от HTTP поля, без письма."""
    if cache is None:
        return
    data = filters.model_dump(mode="json", exclude={"search_request"})
    for name in (
        "trim_level",
        "model_year",
        "generation_code",
        "nominal_engine_volume_cm3",
        "interior_colors",
        "preferred_body_colors",
        "excluded_body_colors",
    ):
        data[name] = getattr(filters, name)
    await cache.set(key, json.dumps(data, ensure_ascii=False).encode(), RESULT_TTL_SECONDS)


@dataclass(frozen=True)
class AnalysisCache:
    """Разделяет анализ по модели, режиму, полному запросу и версии формата."""

    storage: Cache
    model: str
    effort: str

    def key(self, namespace: str, payload: object) -> str:
        """Хеширует параметры вызова без сохранения исходных данных в ключе."""
        return result_key(namespace, json.dumps([self.model, self.effort, payload], sort_keys=True))
