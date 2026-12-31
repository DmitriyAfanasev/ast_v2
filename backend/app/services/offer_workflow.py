"""Подбор автомобиля и подготовка коммерческого предложения по письму."""

import asyncio
import logging
from collections.abc import Callable
from decimal import Decimal
from functools import partial
from json import JSONDecodeError

from pydantic import ValidationError

from app.catalog.model_identity import resolve_catalog_model
from app.core.config import Settings
from app.core.logging import measure_stage
from app.documents.offer import render_offer
from app.domain.catalog_engine import CatalogEngine
from app.domain.mail_thread import EmailSearchRequest
from app.domain.markup import Markup
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.seller_exclusions import NO_SELLER_EXCLUSIONS, SellerRules
from app.llm.engine_lookup import lookup_engine
from app.llm.listing_analysis import analyze_listing
from app.llm.vehicle_request import (
    extract_request,
    extract_requests,
    offer_client,
)
from app.offers.cards.collection import CardCollection
from app.offers.contracts import OfferRequest, PreparedOffer, ReportStage
from app.offers.diagnostics.report import OfferDiagnostics
from app.offers.location import ReadAvitoListing
from app.offers.modification_review import ModificationCatalog, ModificationReview
from app.offers.ports import ListingAnalyzer, OfferAdapters, OfferClients, StructuredClient
from app.offers.progress import OfferStage, ReportProgress
from app.offers.scenarios.extract_requests import ExtractVehicleRequests
from app.offers.scenarios.prepare_batch import (
    BatchOperations,
    load_trim_review,
    prepare_details,
    prepare_from_results,
)
from app.offers.scenarios.prepare_document import render_candidate as _render_candidate
from app.offers.scenarios.prepare_offer import OfferSelection, PrepareOffer
from app.offers.scenarios.prepare_selected_offer import prepare_selected
from app.offers.search.contracts import ProviderFactory, SearchResult
from app.offers.selection.ranking import score_listing
from app.offers.trim_review import TrimCatalog
from app.providers.registry import detail_batch, get_provider, request_providers
from app.quotes.ports import Cache
from app.services.equipment_reference_cache import save_equipment_reference
from app.services.listing_details import load_detail
from app.services.marketplace_search import provider_names, search_marketplaces
from app.services.photo.codex_gallery import prepare_reviewed_photos
from app.services.photo.offer import OfferPhotoClient, OfferPhotos
from app.services.result_cache import (
    AnalysisCache,
    AnalysisCaches,
    read_result,
    result_key,
    save_request,
)
from app.services.supplemental_search import supplemental_search

log = logging.getLogger(__name__)


def offer_adapters(clients: OfferClients | None = None) -> OfferAdapters:
    """Собирает стандартные операции подбора для самостоятельного запуска.

    :param clients: Клиенты внешних сервисов.
    :returns: Адаптеры для подготовки предложений.
    """
    return OfferAdapters(
        extract=extract_request,
        provider=get_provider,
        analyze=analyze_listing,
        review=prepare_reviewed_photos,
        render=render_offer,
        clients=clients,
    )


def request_extractor(
    settings: Settings,
    cache: Cache | None = None,
    adapters: OfferAdapters | None = None,
) -> ExtractVehicleRequests:
    """Связывает сценарий разбора с кэшем, каталогом и клиентами модели.

    :param settings: Настройки приложения.
    :param cache: Кэш повторно используемых результатов.
    :param adapters: Внешние операции сценария.
    :returns: Операция разбора заявок.
    """
    clients = adapters.clients if adapters else None
    extract = adapters.extract if adapters else extract_request

    def key(original: str) -> str:
        """Сохраняет совместимость ключей с ранее разобранными письмами.

        :param original: Исходные данные до преобразования.
        :returns: Ключ кэша разбора исходного письма.
        """
        return result_key(
            "mail-parameters-v9",
            settings.codex_text_model + ":" + settings.codex_text_reasoning_effort + ":" + original,
        )

    async def engine(filters: CarSearchFilters) -> CatalogEngine | None:
        """Уточняет двигатель по открытым данным.

        :param filters: Условия поиска автомобиля.
        :returns: Характеристики двигателя, если есть, иначе None.
        """
        client = clients.engine if clients else offer_client(settings, web_search=True)
        with measure_stage(log, "engine_lookup"):
            if cache is None:
                return await lookup_engine(filters, client)
            return await lookup_engine(filters, client, cache=cache)

    return ExtractVehicleRequests(
        read=lambda original: read_result(cache, key(original), CarSearchFilters),
        save=lambda original, filters: save_request(cache, key(original), filters),
        extract=lambda text: extract(
            text, clients.extraction if clients else offer_client(settings)
        ),
        extract_many=lambda text: extract_requests(
            text, clients.extraction if clients else offer_client(settings)
        ),
        resolve_model=resolve_catalog_model,
        engine=engine,
    )


async def _analyze_detail(
    listing: CarListing,
    client: StructuredClient,
    timeout: int,
    limit: asyncio.Semaphore,
    cache: AnalysisCache | None,
    analyze: ListingAnalyzer,
) -> CarListing:
    """Обогащает описание или сохраняет исходную карточку при сбое анализа.

    :param listing: Карточка объявления.
    :param client: Клиент структурированных запросов к модели.
    :param timeout: Предельное время ожидания в секундах.
    :param limit: Ограничитель числа одновременных запросов.
    :param cache: Кэш анализа или None для работы без кэша.
    :param analyze: Операция анализа объявления.
    :returns: Карточка автомобиля с данными источника.
    """
    if not listing.description_original.strip():
        return listing
    try:
        async with limit:
            result, _ = await asyncio.wait_for(
                analyze(listing, client, cache) if cache else analyze(listing, client),
                timeout=timeout,
            )
        evidence = result.extra.get("codex_listing_evidence")
        log.info(
            "Offer description analysis source=%s id=%s evidence=%s equipment=%s",
            listing.source,
            listing.external_id,
            len(evidence) if isinstance(evidence, dict) else 0,
            len(result.equipment),
        )
        return result
    except Exception as exc:
        log.warning(
            "Анализ описания не выполнен, использованы данные площадки",
            exc_info=not isinstance(exc, (OSError, ValidationError, JSONDecodeError)),
            extra={
                "event_fields": {
                    "operation": "analyze_detail",
                    "provider": listing.source,
                    "listing_id": listing.external_id,
                    "error": type(exc).__name__,
                },
            },
        )
        return listing


async def prepare_selected_offer(
    listing: CarListing,
    settings: Settings,
    vat: Decimal,
    markup: Markup,
    *,
    report_stage: ReportStage,
    excluded_sellers: SellerRules,
    result_cache: Cache | None,
    adapters: OfferAdapters | None = None,
) -> PreparedOffer:
    """Готовит КП по свежей карточке, пропуская поиск и сверку с критериями письма.

    :param listing: Карточка объявления.
    :param settings: Настройки приложения.
    :param vat: Ставка НДС в долях единицы.
    :param markup: Правило расчёта наценки.
    :param report_stage: Сохранение текущего этапа обработки.
    :param excluded_sellers: Правила исключения продавцов.
    :param result_cache: Кэш результатов анализа.
    :param adapters: Внешние операции сценария.
    :returns: Подготовленное предложение.
    """

    async def prepare(selected: CarListing) -> PreparedOffer | None:
        """Проверяет выбранную карточку без дополнительных условий поиска.

        :param selected: Выбранный вариант.
        :returns: Подготовленное КП или None, если подходящий вариант не найден.
        """
        filters = CarSearchFilters()
        request = OfferRequest(
            cards=CardCollection(load_detail, detail_batch),
            vat=vat,
            markup=markup,
            report_stage=report_stage,
            diagnostics=OfferDiagnostics(),
            excluded_sellers=excluded_sellers,
            modifications=ModificationReview(filters, None),
        )
        batch = partial(_batch_analysis, settings, result_cache, adapters or offer_adapters())
        return await prepare_details(batch, request, [selected], filters, None, set(), 1)

    return await prepare_selected(listing, excluded_sellers, prepare)


def _batch_analysis(
    settings: Settings,
    result_cache: Cache | None,
    adapters: OfferAdapters,
    filters: CarSearchFilters,
) -> BatchOperations:
    """Создаёт анализатор одной партии с общим лимитом и кэшем галереи.

    :param settings: Настройки приложения.
    :param result_cache: Кэш результатов анализа.
    :param adapters: Операции загрузки, анализа и подготовки КП.
    :param filters: Условия поиска автомобиля.
    :returns: Операции анализа партии.
    """
    timeout = max(settings.codex_timeout_seconds, 90)
    clients = adapters.clients
    analysis_client = (
        clients.analysis
        if clients
        else offer_client(settings.model_copy(update={"codex_timeout_seconds": timeout}))
    )
    analysis_limit = asyncio.Semaphore(3)
    caches = AnalysisCaches.for_models(settings, result_cache)

    generation = CarSearchFilters(
        generation_code=filters.generation_code,
        restyling=filters.restyling,
    )

    async def analyze_detail(listing: CarListing) -> CarListing:
        """Анализирует карточку с общим для запроса лимитом параллелизма.

        :param listing: Карточка объявления.
        :returns: Карточка автомобиля с данными источника.
        """
        # Анализ текста не меняет заводской индекс и рестайлинг из карточки площадки.
        if (generation.generation_code or generation.restyling) and score_listing(
            listing, generation
        ) is None:
            return listing
        return await _analyze_detail(
            listing,
            analysis_client,
            timeout + 5,
            analysis_limit,
            caches.text,
            adapters.analyze,
        )

    async def remember(listings: list[CarListing]) -> None:
        """Сохраняет подтверждённые характеристики для последующих КП по ссылке.

        :param listings: Карточки объявлений для обработки.
        """
        if result_cache is not None:
            await asyncio.gather(*(save_equipment_reference(result_cache, car) for car in listings))

    photos = OfferPhotos(
        settings,
        filters,
        caches.photos,
        adapters.review,
        clients.photos if clients else OfferPhotoClient(settings),
    )
    return BatchOperations(
        analyze=analyze_detail,
        remember=remember,
        render=partial(_render_candidate, photos=photos, render=adapters.render),
    )


async def prepare_offer(
    text: str | EmailSearchRequest | CarSearchFilters,
    settings: Settings,
    vat: Decimal,
    markup: Markup,
    *,
    report_progress: ReportProgress | None = None,
    on_prepared: Callable[[PreparedOffer], None] | None = None,
    diagnostics: OfferDiagnostics | None = None,
    excluded_sellers: SellerRules = NO_SELLER_EXCLUSIONS,
    trim_catalog: TrimCatalog | None = None,
    result_cache: Cache | None = None,
    provider_factory: ProviderFactory | None = None,
    read_avito: ReadAvitoListing | None = None,
    modification_catalog: ModificationCatalog | None = None,
    adapters: OfferAdapters | None = None,
) -> PreparedOffer | None:
    """Ищет КП в бюджете, сохраняя самое дешёвое готовое КП на случай превышения.

    :param text: Обрабатываемый текст.
    :param settings: Настройки приложения.
    :param vat: Ставка НДС в долях единицы.
    :param markup: Правило расчёта наценки.
    :param report_progress: Сохранение прогресса обработки.
    :param on_prepared: Обратный вызов для готового предложения.
    :param diagnostics: Накопленные результаты и причины отсева.
    :param excluded_sellers: Правила исключения продавцов.
    :param trim_catalog: Справочник комплектаций.
    :param result_cache: Кэш результатов анализа.
    :param provider_factory: Создание клиента площадки.
    :param read_avito: Загрузка оригинальной карточки Авито.
    :param modification_catalog: Каталог модификаций.
    :param adapters: Внешние операции сценария.
    :returns: Подготовленное КП или None, если подходящий вариант не найден.
    """

    async def report_stage(stage: OfferStage) -> None:
        """Передаёт смену этапа работающему воркеру.

        :param stage: Этап обработки заявки.
        """
        if report_progress is not None:
            await report_progress(stage, None)

    if not isinstance(text, CarSearchFilters):
        await report_stage(OfferStage.EXTRACTING_REQUEST)
    if diagnostics is None:
        diagnostics = OfferDiagnostics()
    adapters = adapters or offer_adapters()
    filters = await request_extractor(settings, result_cache, adapters).filters(text)
    trim_review = await load_trim_review(trim_catalog, filters)
    names = provider_names(settings)
    request = OfferRequest(
        cards=CardCollection(load_detail, detail_batch),
        vat=vat,
        markup=markup,
        report_stage=report_stage,
        diagnostics=diagnostics,
        excluded_sellers=excluded_sellers,
        modifications=ModificationReview(filters, modification_catalog),
        read_avito=read_avito,
    )
    provider_factory = request_providers(provider_factory or adapters.provider)
    batch = partial(_batch_analysis, settings, result_cache, adapters)
    selection = OfferSelection(
        request, trim_review, on_prepared, partial(prepare_from_results, batch)
    )

    async def search(attempt: CarSearchFilters) -> dict[str, SearchResult]:
        """Передаёт площадкам зависимости текущей заявки.

        :param attempt: Условия поиска автомобиля.
        :returns: Результаты по площадкам.
        """
        return await search_marketplaces(
            names,
            attempt,
            report_progress,
            diagnostics=diagnostics,
            provider_factory=provider_factory,
            codex_timeout=settings.codex_timeout_seconds,
        )

    additional = partial(supplemental_search, report_stage=report_stage, diagnostics=diagnostics)
    return await PrepareOffer(search, additional).execute(filters, selection)
