"""Запуск площадок, преобразование фильтров и диагностика отказов."""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable

import httpx

from app.core.config import Settings, get_settings
from app.domain.fuel import allows_petrol_hybrids
from app.domain.location import requested_cities
from app.domain.mercedes import e_class_search_indexes, g_class_amg_model
from app.domain.model_alternatives import model_alternatives
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.taxonomy import color_alternatives, lexus_search_variant
from app.providers.base import (
    Provider,
    ProviderAccessRestricted,
    ProviderRequestRejected,
    ProviderUnavailable,
)
from app.providers.codex_search import CodexSearchError, codex_search_timeout
from app.providers.model_identity import resolve_catalog_model
from app.providers.model_routes import auto_ru_generation_paths, catalog_model_path
from app.providers.registry import PROVIDER_ALIASES, get_provider
from app.services.leasing_selection import (
    SEARCH_RECENT_DAYS,
)
from app.services.offer_diagnostics import (
    OfferDiagnostics,
)
from app.services.offer_progress import OfferStage, ProviderSearchStatus, ReportProgress

log = logging.getLogger(__name__)


PROVIDER_LABELS = {
    "auto_ru": "Auto.ru", "drom": "Дром", "avito": "Авито", "codex": "Codex",
    "avtonika": "Автоника (Авито)",
}


class OfferPreparationError(RuntimeError):
    """Причина сбоя подготовки КП, пригодная для отображения в истории писем."""


type SearchResult = tuple[Provider, list[CarListing]]
type ProviderFactory = Callable[[str], Provider]


def _marketplace_filters(filters: CarSearchFilters) -> CarSearchFilters:
    """Строит запрос площадки с учётом частично заполненных карточек."""
    filters = resolve_catalog_model(filters)
    if filters.sort_by_price:
        # Исходное письмо вернуло бы снятые ограничения в запрос веб-поиска.
        petrol_only = filters.fuel_type == "petrol" and not allows_petrol_hybrids(filters)
        filters = filters.model_copy(
            update={"search_request": "", "preferences": "без гибридов" if petrol_only else ""},
        )
    lexus_variant = (
        lexus_search_variant(filters.model, filters.modification)
        if filters.brand == "Lexus" and filters.model
        else None
    )
    g_class_amg = (
        g_class_amg_model(filters.model, filters.modification)
        if filters.brand == "Mercedes-Benz" and filters.model
        else None
    )
    search_filters = CarSearchFilters(
        brand=filters.brand,
        model=filters.model,
        modification=filters.modification
        if (
            filters.catalog_engine or e_class_search_indexes(filters) or lexus_variant or g_class_amg
            or (filters.brand == "Cadillac" and filters.model == "Escalade")
        )
        else None,
        city=filters.city,
        restyling=filters.restyling,
        generation_code=filters.generation_code,
        trim_level=filters.trim_level,
        countries=["RU"],
        limit=100,
        sort_by_price=True,
        year_from=filters.year_from,
        year_to=filters.year_to,
        model_year=filters.model_year,
        search_colors=color_alternatives(filters.color),
        search_max_mileage_km=filters.max_mileage_km,
        engine_volume_cm3=filters.engine_volume_cm3,
        nominal_engine_volume_cm3=filters.nominal_engine_volume_cm3,
        power_hp=filters.power_hp,
        fuel_type=filters.fuel_type,
        transmission=filters.transmission,
        drive=filters.drive,
        body_type=filters.body_type,
        steering_wheel=filters.steering_wheel,
        trim=filters.trim,
        preferences=filters.preferences,
        search_request=filters.search_request,
        vat_required=filters.vat_required,
        excluded_interior_colors=filters.excluded_interior_colors,
        interior_colors=filters.interior_colors,
        preferred_body_colors=filters.preferred_body_colors,
        excluded_body_colors=filters.excluded_body_colors,
        search_recent_days=filters.search_recent_days or SEARCH_RECENT_DAYS,
        search_no_damage=True,
        search_in_stock=True,
    )
    return search_filters.with_catalog_engine(filters.catalog_engine).with_generation(
        filters.generation,
        body_code=filters.body_code,
    )


def _provider_names(settings: Settings) -> list[str]:
    """Определяет включённые площадки в порядке отправки запросов."""
    configured = [name.strip().lower() for name in settings.enabled_providers.split(",")]
    names = list(
        dict.fromkeys(
            canonical
            for name in configured
            if (canonical := PROVIDER_ALIASES.get(name, name)) in PROVIDER_LABELS
        )
    )
    if not names:
        raise OfferPreparationError("Поиск недоступен. Ни одна площадка объявлений не настроена.")
    log.info("Leasing Russian providers: %s", names)
    return names


def _provider_filters(
    name: str,
    filters: CarSearchFilters,
    search_filters: CarSearchFilters,
) -> CarSearchFilters:
    """Уточняет название модели, год и границы цены с учётом возможностей источника."""
    provider_filters = search_filters
    model = (search_filters.model or "").replace(" ", "")
    badge = re.match(r"^(\d{3})(?=\s|$)", filters.modification or "")
    combined = re.fullmatch(r"([a-zA-Z]{2,})(\d{3})", model)
    if (
        name == "drom"
        and re.fullmatch(r"[a-zA-Z]{2,}", model)
        and badge
        and not catalog_model_path(filters.brand, search_filters.model, "drom")
        and not (filters.brand == "Lexus" and lexus_search_variant(model, filters.modification))
    ):
        provider_filters = provider_filters.model_copy(update={"model": model + badge[1]})
    elif (
        name == "auto_ru"
        and combined
        and filters.brand != "Lexus"
        and not catalog_model_path(filters.brand, search_filters.model, "auto_ru")
    ):
        provider_filters = provider_filters.model_copy(update={"model": combined[1]})
    if filters.year_from is not None or filters.year_to is not None:
        provider_filters = provider_filters.model_copy(
            update={
                "year_from": filters.year_from,
                "year_to": filters.year_to,
            }
        )
    if name == "avito" and filters.currency == "RUB":
        # Цена объявления и бюджет КП с учётом наценки имеют разные границы.
        provider_filters = provider_filters.model_copy(
            update={
                "price_min": filters.price_min,
                "price_max": filters.price_max,
                "currency": filters.currency,
            },
        )
    return provider_filters


async def _search_alternative_models(
    name: str,
    provider: Provider,
    filters: CarSearchFilters,
    search_filters: CarSearchFilters,
) -> SearchResult:
    """Объединяет самостоятельные поиски допустимых моделей одной площадки."""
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
            )
        except Exception as exc:
            last_error = exc
            if isinstance(exc, ProviderAccessRestricted):
                break
            log.warning("Leasing provider %s failed for model %s", name, model)
            continue
        succeeded = True
        for listing in listings:
            merged.setdefault((listing.source, listing.external_id), listing)
    if not succeeded and last_error is not None:
        raise last_error
    return provider, list(merged.values())


async def _search_provider(
    name: str,
    provider: Provider,
    filters: CarSearchFilters,
    search_filters: CarSearchFilters,
) -> SearchResult:
    """Ищет объявления на одной площадке с повтором временного сбоя."""
    if len(model_alternatives(search_filters.model)) > 1:
        return await _search_alternative_models(name, provider, filters, search_filters)
    provider_filters = _provider_filters(name, filters, search_filters)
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
        "Leasing search filters provider=%s filters=%s",
        name,
        provider_filters.model_dump(mode="json", include=logged_fields, exclude_none=True),
    )
    variants = max(1, len(e_class_search_indexes(provider_filters)))
    cities = max(1, len(requested_cities(provider_filters.city)))
    routes = len(auto_ru_generation_paths(provider_filters)) if name == "auto_ru" else 1
    # Ограничиваем суммарный бюджет, поскольку число направлений во входящем письме произвольно.
    batches = min(4, cities * max(1, routes))
    timeout = (
        codex_search_timeout(get_settings().codex_timeout_seconds, variants=variants)
        if name == "codex"
        else 130 * variants * batches
    )
    deadline = asyncio.get_running_loop().time() + timeout

    async def search(criteria: CarSearchFilters) -> list[CarListing]:
        """Делит срок между первой попыткой, повтором и альтернативным названием."""
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError
        async with asyncio.timeout_at(deadline):
            return await provider.search(criteria)

    first_codex_error: CodexSearchError | None = None
    for attempt in range(2):
        try:
            found = await search(provider_filters)
            break
        except (
            ProviderUnavailable,
            TimeoutError,
            httpx.TimeoutException,
            httpx.NetworkError,
        ) as exc:
            if isinstance(exc, (ProviderAccessRestricted, ProviderRequestRejected)):
                raise
            if attempt or asyncio.get_running_loop().time() + 1 >= deadline:
                if first_codex_error is not None and isinstance(exc, CodexSearchError):
                    raise CodexSearchError(
                        f"Первая попытка. {first_codex_error}\nПовторная попытка. {exc}",
                    ) from exc
                raise
            if isinstance(exc, CodexSearchError):
                first_codex_error = exc
            log.warning("Leasing provider %s failed temporarily; retrying search once", name)
            await asyncio.sleep(1)
    if name == "drom" and provider_filters.model != search_filters.model:
        alternate = provider_filters.model_copy(update={"model": search_filters.model})
        try:
            more = await search(alternate)
            seen = {(item.source, item.external_id) for item in found}
            found.extend(item for item in more if (item.source, item.external_id) not in seen)
        except Exception:
            if not found:
                raise
            log.warning("Additional model search failed for %s", name)
    return provider, found


async def _search_marketplaces(
    names: list[str],
    filters: CarSearchFilters,
    report_progress: ReportProgress | None,
    *,
    diagnostics: OfferDiagnostics | None = None,
    provider_factory: ProviderFactory | None = None,
    on_result: Callable[[str, SearchResult], Awaitable[None]] | None = None,
) -> dict[str, SearchResult]:
    """Возвращает и пустые успешные выдачи, прерывая поиск лишь при отказе всех площадок."""
    search_filters = _marketplace_filters(filters)
    if diagnostics is not None:
        diagnostics.record_search(search_filters)
    log.info(
        "Leasing marketplace filters: recent_days=%s no_damage=%s in_stock=%s; "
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
        """Выполняет поиск и обновляет статус одной площадки."""
        try:
            provider = (provider_factory or get_provider)(name)
            result: SearchResult | Exception = await _search_provider(
                name,
                provider,
                filters,
                search_filters,
            )
        except Exception as exc:
            result = exc
        if report_progress is not None:
            # The search tasks share the progress reporter's database session.
            async with progress_lock:
                states[name] = (
                    ProviderSearchStatus.FAILED
                    if isinstance(result, Exception)
                    else ProviderSearchStatus.DONE
                )
                await report_progress(OfferStage.SEARCHING, states.copy())
                if (
                    on_result and ProviderSearchStatus.SEARCHING not in states.values()
                    and ProviderSearchStatus.DONE in states.values()
                ):
                    await report_progress(OfferStage.LOADING_LISTINGS, None)
        if on_result is not None and not isinstance(result, Exception):
            await on_result(name, result)
        return result

    search_tasks = [asyncio.create_task(search_with_progress(name)) for name in names]
    await asyncio.gather(*search_tasks, return_exceptions=True)
    results = [task.result() for task in search_tasks]
    successful: dict[str, SearchResult] = {}
    failed_sources = []
    for name, result in zip(names, results, strict=True):
        if isinstance(result, BaseException):
            log.warning(
                "Leasing provider %s failed: reason=%s exceptions=%s",
                name,
                _provider_failure_reason(result),
                _exception_types(result),
            )
            if isinstance(result, CodexSearchError):
                failed_sources.append(str(result))
                continue
            source = PROVIDER_LABELS.get(name, name)
            if isinstance(result, ProviderAccessRestricted):
                reason = "площадка ограничила доступ"
            elif isinstance(result, (TimeoutError, httpx.TimeoutException)) or isinstance(
                result.__cause__, (TimeoutError, httpx.TimeoutException)
            ):
                reason = "площадка не ответила вовремя"
            elif isinstance(result, ProviderRequestRejected):
                reason = "площадка отклонила запрос"
                if result.status_code is not None:
                    reason += f" (HTTP {result.status_code})"
            else:
                reason = "ошибка поиска на площадке"
            failed_sources.append(f"{source} — {reason}")
        else:
            successful[name] = result
            log.info("Leasing provider %s returned %s listings", name, len(result[1]))
    if failed_sources and not successful:
        raise OfferPreparationError(
            "\n".join((*failed_sources, "Сравнить цены и подготовить КП не получилось.")),
        )
    return successful


def _provider_failure_reason(error: BaseException) -> str:
    """Возвращает безопасную категорию отказа без текста исключения и данных запроса."""
    if isinstance(error, ProviderAccessRestricted):
        return "access_restricted"
    if isinstance(error, ProviderRequestRejected):
        return f"request_rejected_http_{error.status_code or 'unknown'}"
    if isinstance(error, (TimeoutError, httpx.TimeoutException)):
        return "timeout"
    if isinstance(error, ProviderUnavailable):
        return error.reason.value
    return "unexpected_error"


def _exception_types(error: BaseException) -> str:
    """Возвращает типы цепочки причин без потенциально закрытых сообщений."""
    types: list[str] = []
    current: BaseException | None = error
    while current is not None and len(types) < 5:
        types.append(type(current).__name__)
        current = current.__cause__
    return " -> ".join(types)
