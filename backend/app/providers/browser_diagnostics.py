"""Подготовка путей для диагностических снимков страниц."""

import logging
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from app.core.config import get_settings

log = logging.getLogger(__name__)


def log_search_request(provider: str, url: str) -> None:
    """Записывает маршрут поиска и разрешённые параметры без учётных данных и токенов.

    :param provider: Имя источника объявлений.
    :param url: Адрес ресурса.
    """
    allowed = {
        "with_discount",
        "sort",
        "displacement_from",
        "displacement_to",
        "power_from",
        "power_to",
        "engine_group",
        "gear_type",
        "steering_wheel",
        "in_stock",
        "resolution_filter",
        "top_days",
        "year_from",
        "year_to",
        "km_age_to",
        "color",
        "mv",
        "xv",
        "minpower",
        "maxpower",
        "transmission[]",
        "privod",
        "whereabouts[]",
        "damaged",
        "minyear",
        "maxyear",
        "maxprobeg",
        "order",
        "colorid[]",
        "unsold",
    }
    parts = urlsplit(url)
    params = {key: values for key, values in parse_qs(parts.query).items() if key in allowed}
    log.info(
        "Marketplace search request provider=%s path=%s params=%s",
        provider,
        parts.path,
        params,
    )


def screenshot_path(provider: str) -> Path | None:
    """Создаёт папку и уникальный путь PNG или отключает запись при ошибке доступа.

    :param provider: Имя источника объявлений.
    :returns: Путь к файлам текущей операции, если есть, иначе None.
    """
    directory = get_settings().browser_error_screenshot_dir
    if not directory:
        return None
    try:
        path = Path(directory)
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        return path / f"{provider}-{timestamp}-{uuid4().hex}.png"
    except OSError as exc:
        log.warning("Browser screenshot directory unavailable: %s", type(exc).__name__)
        return None
