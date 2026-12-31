"""Запуск площадок, преобразование фильтров и диагностика отказов."""
import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterator

import httpx

from app.core.config import Settings, get_settings
from app.domain.location import requested_cities
from app.domain.mercedes import e_class_search_indexes
from app.domain.model_alternatives import model_alternatives
from app.domain.schemas import CarListing, CarSearchFilters
from app.offers.diagnostics.report import OfferDiagnostics
from app.offers.progress import OfferStage, ProviderSearchStatus, ReportProgress
from app.offers.search.contracts import OfferPreparationError as OfferPreparationError
from app.offers.search.contracts import ProviderFactory as ProviderFactory
from app.offers.search.contracts import SearchResult as SearchResult
from app.offers.search.filters import marketplace_filters
from app.providers.base import (
    Provider,
    ProviderAccessRestricted,
    ProviderRequestRejected,
    ProviderUnavailable,
)
from app.providers.codex_search import CodexSearchError, codex_search_timeout
from app.providers.model_routes import auto_ru_generation_paths
from app.providers.registry import PROVIDER_ALIASES, get_provider
from app.services.provider_filter_rules import provider_filters as _provider_filters
from app.services.provider_retry import retry_delay

log = logging.getLogger(__name__)


PROVIDER_LABELS = {
    "auto_ru": "Auto.ru", "drom": "Дром", "avito": "Авито", "codex": "Codex",
    "avtonika": "Автоника (Авито)",
}


def provider_names(settings: Settings) -> list[str]:
    """Определяет включённые площадки в порядке отправки запросов.

    :param settings: Настройки приложения.
    :returns: Названия источников поиска.
    :raises OfferPreparationError: Поиск недоступен. Ни одна площадка объявлений не настроена.
    """
    configured = [name.strip().lower() for name in settings.enabled_providers.split(",")]
    unsupported = list(
        dict.fromkeys(
            name
            for name in configured
            if name and PROVIDER_ALIASES.get(name, name) not in PROVIDER_LABELS
        )
    )
    if unsupported:
        log.warning("Unsupported offer providers in configuration: %s", unsupported)
    names = list(
        dict.fromkeys(
            canonical
            for name in configured
            if (canonical := PROVIDER_ALIASES.get(name, name)) in PROVIDER_LABELS
        )
    )
    if not names:
        raise OfferPreparationError("Поиск недоступен. Ни одна площадка объявлений не настроена.")
    log.info("Offer Russian providers: %s", names)
    return names


async def _search_alternative_models(
    name: str,
    provider: Provider,
    filters: CarSearchFilters,
    search_filters: CarSearchFilters,
    diagnostics: OfferDiagnostics | None,
    codex_timeout: int | None,
) -> SearchResult:
    """Объединяет самостоятельные поиски допустимых моделей одной площадки.

    :param name: Имя для поиска или отображения.
    :param provider: Клиент площадки объявлений.
    :param filters: Условия поиска автомобиля.
    :param search_filters: Условия поиска автомобиля.
    :param diagnostics: Накопленные результаты и причины отсева.
    :param codex_timeout: Предел ожидания Codex в секундах.
    :returns: Результат поиска с диагностикой.
    """
    alternatives = model_alternatives(search_filters.model)
    merged: dict[tuple[str, str], CarListing] = {}
    last_error: Exception | None = None
    succeeded = False
    for model in alternatives:
        try:
            _, listings = await _search_provider(
                name,
                provider,
                filters.model_copy(update={"model": model}),
                search_filters.model_copy(update={"model": model}),
                diagnostics,
                codex_timeout,
            )
        except Exception as exc:
            last_error = exc
            if diagnostics is not None:
                diagnostics.record_failure(name, provider_failure_reason(exc))
            if isinstance(exc, ProviderAccessRestricted):
                break
            log.warning("Offer provider %s failed for model %s", name, model)
            continue
        succeeded = True
        for listing in listings:
            merged.setdefault((listing.source, listing.external_id), listing)
    if not succeeded and last_error is not None:
        raise last_error
    return provider, list(merged.values())


def _log_filters(name: str, provider_filters: CarSearchFilters) -> None:
    """Записывает только разрешённые поля, исключая исходный текст письма.

    :param name: Имя для поиска или отображения.
    :param provider_filters: Условия поиска автомобиля.
    """
    logged_fields = {
        "brand",
        "model",
        "city",
        "restyling",
        "modification",
        "trim",
        "year_from",
        "year_to",
        "engine_volume_cm3",
        "power_hp",
        "fuel_type",
        "transmission",
        "drive",
        "body_type",
        "steering_wheel",
        "search_colors",
        "search_max_mileage_km",
        "search_recent_days",
        "search_no_damage",
        "search_in_stock",
        "vehicle_condition",
        "sort_by_price",
        "countries",
    }
    log.info(
        "Offer search filters provider=%s filters=%s",
        name,
        provider_filters.model_dump(mode="json", include=logged_fields, exclude_none=True),
    )


def _search_timeout(
    name: str,
    provider_filters: CarSearchFilters,
    codex_timeout: int | None,
) -> int:
    """Определяет общий бюджет в секундах для вариантов модели и маршрутов.

    :param name: Имя для поиска или отображения.
    :param provider_filters: Условия поиска автомобиля.
    :param codex_timeout: Предел ожидания Codex в секундах.
    :returns: Время ожидания поиска в секундах.
    """
    variants = max(1, len(e_class_search_indexes(provider_filters)))
    cities = max(1, len(requested_cities(provider_filters.city)))
    routes = len(auto_ru_generation_paths(provider_filters)) if name == "auto_ru" else 1
    # Ограничиваем суммарный бюджет, поскольку число направлений во входящем письме произвольно.
    batches = min(4, cities * max(1, routes))
    if name != "codex":
        return 130 * variants * batches
    if codex_timeout is None:
        codex_timeout = get_settings().codex_timeout_seconds
    return codex_search_timeout(codex_timeout, variants=variants)


type Search = Callable[[CarSearchFilters], Awaitable[list[CarListing]]]


async def _search_with_retry(
    name: str,
    search: Search,
    provider_filters: CarSearchFilters,
    deadline: float,
) -> list[CarListing]:
    """Повторяет временный отказ, не выходя за общий срок запроса.

    :param name: Имя для поиска или отображения.
    :param search: Операция поиска объявлений.
    :param provider_filters: Условия поиска автомобиля.
    :param deadline: Предельный момент по монотонным часам цикла событий.
    :returns: Карточки объявлений в порядке выдачи.
    :raises CodexSearchError: Поиск через Codex не дал пригодного ответа.
    """
    first_codex_error: CodexSearchError | None = None
    for attempt in range(3):
        try:
            found = await search(provider_filters)
            break
        except (
            ProviderUnavailable,
            TimeoutError,
            httpx.TimeoutException,
            httpx.NetworkError,
        ) as exc:
            delay = retry_delay(name, exc, attempt)
            if delay is None or asyncio.get_running_loop().time() + delay >= deadline:
                if first_codex_error is not None and isinstance(exc, CodexSearchError):
                    raise CodexSearchError(
                        f"Первая попытка. {first_codex_error}\nПовторная попытка. {exc}",
                    ) from exc
                raise
            if isinstance(exc, CodexSearchError):
                first_codex_error = exc
            fields = _failure_fields(name, exc, "retry")
            fields.update(attempt=attempt + 1, delay_seconds=delay)
            log.warning(
                "Offer provider %s failed temporarily; retrying search",
                name,
                extra={"event_fields": fields},
            )
            await asyncio.sleep(delay)
    return found


async def _append_drom_alternative(
    search: Search,
    alternate: CarSearchFilters,
    found: list[CarListing],
    diagnostics: OfferDiagnostics | None,
) -> None:
    """Дополняет выдачу Дрома исходным именем, сохраняя уже найденные машины.

    :param search: Операция поиска объявлений.
    :param alternate: Условия поиска автомобиля.
    :param found: Найденные объявления.
    :param diagnostics: Накопленные результаты и причины отсева.
    """
    try:
        more = await search(alternate)
        seen = {(item.source, item.external_id) for item in found}
        found.extend(item for item in more if (item.source, item.external_id) not in seen)
    except Exception as exc:
        if not found:
            raise
        if diagnostics is not None:
            diagnostics.record_failure("drom", provider_failure_reason(exc))
        log.warning("Additional model search failed for %s", "drom")


async def _search_provider(
    name: str,
    provider: Provider,
    filters: CarSearchFilters,
    search_filters: CarSearchFilters,
    diagnostics: OfferDiagnostics | None,
    codex_timeout: int | None,
) -> SearchResult:
    """Ищет объявления на одной площадке с повтором временного сбоя.

    :param name: Имя для поиска или отображения.
    :param provider: Клиент площадки объявлений.
    :param filters: Условия поиска автомобиля.
    :param search_filters: Условия поиска автомобиля.
    :param diagnostics: Накопленные результаты и причины отсева.
    :param codex_timeout: Предел ожидания Codex в секундах.
    :returns: Результат поиска с диагностикой.
    """
    if len(model_alternatives(search_filters.model)) > 1:
        return await _search_alternative_models(
            name, provider, filters, search_filters, diagnostics, codex_timeout,
        )
    provider_filters = _provider_filters(name, filters, search_filters)
    _log_filters(name, provider_filters)
    timeout = _search_timeout(name, provider_filters, codex_timeout)
    deadline = asyncio.get_running_loop().time() + timeout

    async def search(criteria: CarSearchFilters) -> list[CarListing]:
        """Делит срок между первой попыткой, повтором и альтернативным названием.

        :param criteria: Условия поиска автомобиля.
        :returns: Карточки объявлений в порядке выдачи.
        :raises TimeoutError: Истекло время ожидания.
        """
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError
        async with asyncio.timeout_at(deadline):
            return await provider.search(criteria)

    found = await _search_with_retry(name, search, provider_filters, deadline)
    if name == "drom" and provider_filters.model != search_filters.model:
        alternate = provider_filters.model_copy(update={"model": search_filters.model})
        await _append_drom_alternative(search, alternate, found, diagnostics)
    return provider, found


async def search_marketplaces(
    names: list[str],
    filters: CarSearchFilters,
    report_progress: ReportProgress | None,
    *,
    diagnostics: OfferDiagnostics | None = None,
    provider_factory: ProviderFactory | None = None,
    codex_timeout: int | None = None,
) -> dict[str, SearchResult]:
    """Возвращает и пустые успешные выдачи, прерывая поиск лишь при отказе всех площадок.

    :param names: Варианты имён.
    :param filters: Условия поиска автомобиля.
    :param report_progress: Сохранение прогресса обработки.
    :param diagnostics: Накопленные результаты и причины отсева.
    :param provider_factory: Создание клиента площадки.
    :param codex_timeout: Предел ожидания Codex в секундах.
    :returns: Результаты по площадкам.
    :raises OfferPreparationError: Подготовка предложения прервана.
    """
    search_filters = marketplace_filters(filters)
    if diagnostics is not None:
        diagnostics.record_search(search_filters.model_copy(update={"color": filters.color}))
    log.info(
        "Offer marketplace filters: recent_days=%s no_damage=%s in_stock=%s; "
        "listings filtered by the marketplace are not individually visible",
        search_filters.search_recent_days,
        search_filters.search_no_damage,
        search_filters.search_in_stock,
    )
    states = dict.fromkeys(names, ProviderSearchStatus.SEARCHING)
    progress_lock = asyncio.Lock()
    if report_progress is not None:
        await report_progress(OfferStage.SEARCHING, states.copy())

    async def search_with_progress(name: str) -> SearchResult | Exception:
        """Выполняет поиск и обновляет статус одной площадки.

        :param name: Имя для поиска или отображения.
        :returns: Результат поиска или исключение площадки.
        """
        started = time.monotonic()
        try:
            provider = (provider_factory or get_provider)(name)
            result: SearchResult | Exception = await _search_provider(
                name,
                provider,
                filters,
                search_filters,
                diagnostics,
                codex_timeout,
            )
        except Exception as exc:
            result = exc
        if diagnostics is not None:
            if isinstance(result, Exception):
                diagnostics.record_failure(name, provider_failure_reason(result))
            else:
                diagnostics.record_listings(name, result[1])
        _log_search_result(name, result, round((time.monotonic() - started) * 1000))
        if report_progress is not None:
            # The search tasks share the progress reporter's database session.
            async with progress_lock:
                states[name] = (
                    ProviderSearchStatus.FAILED
                    if isinstance(result, Exception)
                    else ProviderSearchStatus.DONE
                )
                await report_progress(OfferStage.SEARCHING, states.copy())
        return result

    search_tasks = [asyncio.create_task(search_with_progress(name)) for name in names]
    await asyncio.gather(*search_tasks, return_exceptions=True)
    results = [task.result() for task in search_tasks]
    successful: dict[str, SearchResult] = {}
    failed_sources = []
    for name, result in zip(names, results, strict=True):
        if isinstance(result, BaseException):
            failed_sources.append(_failure_message(name, result))
        else:
            successful[name] = result
    if failed_sources and not successful:
        raise OfferPreparationError(
            "\n".join((*failed_sources, "Сравнить цены и подготовить КП не получилось.")),
        )
    return successful


def _causes(error: BaseException) -> Iterator[BaseException]:
    """Обходит до пяти уровней причин, включая ошибку повторной попытки.

    :param error: Последний отказ поиска.
    :yields: Исключения от внешней обёртки до первопричины.
    """
    for _ in range(5):
        yield error
        if error.__cause__ is None:
            return
        error = error.__cause__


def _is_timeout(error: BaseException) -> bool:
    """Распознаёт таймаут площадки и обёрнутый таймаут транспорта.

    :param error: Сведения о сбое.
    :returns: True, если превышено время ожидания.
    """
    timeouts = (TimeoutError, httpx.TimeoutException)
    return any(isinstance(cause, timeouts) for cause in _causes(error))


def _failure_message(name: str, error: BaseException) -> str:
    """Формирует причину для истории заявки при отказе всех источников.

    :param name: Имя для поиска или отображения.
    :param error: Сведения о сбое.
    :returns: Сообщение об ошибке.
    """
    if isinstance(error, CodexSearchError):
        return str(error)
    source = PROVIDER_LABELS.get(name, name)
    if isinstance(error, ProviderAccessRestricted):
        reason = "площадка ограничила доступ"
    elif _is_timeout(error):
        reason = "площадка не ответила вовремя"
    elif isinstance(error, ProviderRequestRejected):
        reason = "площадка отклонила запрос"
        if error.status_code is not None:
            reason += f" (HTTP {error.status_code})"
    else:
        reason = "ошибка поиска на площадке"
    return f"{source} — {reason}"


def _failure_fields(name: str, error: BaseException, outcome: str) -> dict[str, str | int]:
    """Собирает безопасные поля отказа для повтора и итоговой записи поиска.

    :param name: Имя для поиска или отображения.
    :param error: Сведения о сбое.
    :param outcome: Исход операции.
    :returns: Параметры запроса или диагностики.
    """
    fields: dict[str, str | int] = {
        "event": "marketplace_search",
        "provider": name,
        "outcome": outcome,
        "reason": provider_failure_reason(error),
        "exceptions": exception_types(error),
    }
    if isinstance(error, ProviderUnavailable) and error.status_code is not None:
        fields["http_status"] = error.status_code
    return fields


def _log_search_result(name: str, result: SearchResult | Exception, duration_ms: int) -> None:
    """Фиксирует итог поиска с повторами до ожидания остальных площадок.

    :param name: Имя для поиска или отображения.
    :param result: Результат выполнения операции.
    :param duration_ms: Длительность в мс.
    """
    if isinstance(result, Exception):
        fields = _failure_fields(name, result, "failed")
        fields["duration_ms"] = duration_ms
        log.warning(
            "Offer provider %s failed: reason=%s exceptions=%s",
            name,
            fields["reason"],
            fields["exceptions"],
            extra={"event_fields": fields},
        )
        return
    count = len(result[1])
    log.info(
        "Offer provider %s returned %s listings",
        name,
        count,
        extra={
            "event_fields": {
                "event": "marketplace_search",
                "provider": name,
                "outcome": "found" if count else "empty",
                "duration_ms": duration_ms,
                "listing_count": count,
            },
        },
    )


def provider_failure_reason(error: BaseException) -> str:
    """Возвращает безопасную категорию отказа без текста исключения и данных запроса.

    :param error: Сведения о сбое.
    :returns: Причина отказа площадки.
    """
    if isinstance(error, ProviderAccessRestricted):
        return "access_restricted"
    if isinstance(error, ProviderRequestRejected):
        return f"request_rejected_http_{error.status_code or 'unknown'}"
    if _is_timeout(error):
        return "timeout"
    if isinstance(error, ProviderUnavailable):
        return error.reason.value
    return "unexpected_error"


def exception_types(error: BaseException) -> str:
    """Возвращает типы цепочки причин без потенциально закрытых сообщений.

    :param error: Сведения о сбое.
    :returns: Имена типов исключений.
    """
    return " -> ".join(type(cause).__name__ for cause in _causes(error))
