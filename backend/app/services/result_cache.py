"""Ключи и типизированное чтение необязательного кэша результатов модели."""

import json
import logging
from dataclasses import dataclass

from pydantic import BaseModel, ValidationError

from app.core.config import Settings
from app.domain.schemas import CarSearchFilters
from app.offers.cache import AnalysisCache as AnalysisCache
from app.offers.cache import result_key as result_key
from app.quotes.ports import Cache

log = logging.getLogger(__name__)
RESULT_TTL_SECONDS = 60 * 60


async def read_result[Model: BaseModel](
    cache: Cache | None,
    key: str,
    model: type[Model],
) -> Model | None:
    """Проверяет сохранённый результат по модели, повреждение считает промахом.

    :param cache: Кэш повторно используемых результатов.
    :param key: Ключ записи.
    :param model: Модель для проверки сохранённого результата.
    :returns: Проверенный результат из кэша, если есть, иначе None.
    """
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
    """Записывает проверенный результат на час.

    :param cache: Кэш повторно используемых результатов.
    :param key: Ключ записи.
    :param result: Результат выполнения операции.
    """
    if cache is not None:
        await cache.set(key, result.model_dump_json().encode(), RESULT_TTL_SECONDS)


async def save_request(cache: Cache | None, key: str, filters: CarSearchFilters) -> None:
    """Сохраняет условия до обогащения каталогом, включая скрытые от HTTP поля, без письма.

    :param cache: Кэш повторно используемых результатов.
    :param key: Ключ записи.
    :param filters: Условия поиска автомобиля.
    """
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
class AnalysisCaches:
    """Разделяет кэши текста и фотографий по моделям и режимам рассуждения.

    :ivar text: Кэш текстового анализа или None для отключения.
    :ivar photos: Кэш проверки снимков или None для отключения.
    """

    text: AnalysisCache | None
    photos: AnalysisCache | None

    @classmethod
    def for_models(cls, settings: Settings, storage: Cache | None) -> "AnalysisCaches":
        """Использует одинаковые ключи из письма и из прямой ссылки.

        :param settings: Настройки приложения.
        :param storage: Хранилище данных.
        :returns: Кэши для выбранных моделей.
        """
        if storage is None:
            return cls(None, None)
        return cls(
            AnalysisCache(storage, settings.codex_text_model, settings.codex_text_reasoning_effort),
            AnalysisCache(
                storage, settings.codex_photo_model, settings.codex_photo_reasoning_effort
            ),
        )
