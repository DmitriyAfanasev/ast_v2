"""Ключи и типизированное чтение необязательного кэша результатов модели."""

import json
import logging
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


async def save_result(
    cache: Cache | None,
    key: str,
    result: BaseModel,
    *,
    exclude: set[str] | None = None,
) -> None:
    """Записывает проверенный результат на семь дней без исключённых приватных полей."""
    if cache is not None:
        value = result.model_dump(mode="json", exclude=exclude)
        if isinstance(result, CarSearchFilters):
            for name in ("trim_level", "model_year", "generation_code"):
                value[name] = getattr(result, name)
        raw = json.dumps(value, ensure_ascii=False)
        await cache.set(key, raw.encode(), RESULT_TTL_SECONDS)
