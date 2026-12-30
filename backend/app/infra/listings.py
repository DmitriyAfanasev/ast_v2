"""Получение объявления с проверкой адреса площадки."""

import asyncio
import ipaddress
import logging
import socket
from decimal import Decimal

import httpx

from app.core.config import OfferPricing, get_settings
from app.documents.offer import proposal_features, render_offer
from app.domain.errors import InvalidListing
from app.domain.quote_contacts import QuoteContacts
from app.domain.schemas import CarListing, CarSearchFilters
from app.llm.equipment import clean_equipment, normalize_equipment
from app.llm.listing_analysis import analyze_listing
from app.llm.vehicle_request import offer_client, photo_client
from app.offers.models import OfferCandidate
from app.offers.selection.pricing import final_price
from app.offers.selection.vat import listing_vat
from app.parsers.auto_ru import AutoRuListingSold
from app.parsers.drom import DromListingClosed
from app.providers.auto_ru import AutoRuProvider
from app.providers.avito import AvitoAccessRestricted, AvitoProvider
from app.providers.base import (
    ProviderAccessRestricted,
    ProviderRequestRejected,
    ProviderUnavailable,
)
from app.providers.drom import DromProvider
from app.providers.playwright_pages import AutoRuPage, VisibleAutoRuLoader
from app.quotes.links import resolve_link as resolve_link
from app.quotes.models import PreparedQuote, QuoteBranding, QuoteError, QuoteStage, VehicleInfo
from app.quotes.ports import Cache, ReportStage
from app.services.cover_cache import CoverCache
from app.services.equipment_enrichment import MIN_PROPOSAL_FEATURES, matching_equipment_listing
from app.services.equipment_reference_cache import read_equipment_reference
from app.services.photo_review import prepare_reviewed_photos
from app.services.result_cache import AnalysisCache

log = logging.getLogger(__name__)


REFERENCE_TIMEOUT_SECONDS = 25.0


async def _reference_from(
    provider: AutoRuProvider | DromProvider,
    listing: CarListing,
    filters: CarSearchFilters,
) -> CarListing | None:
    """Возвращает первую сопоставимую версию с достаточным оснащением одной площадки."""
    try:
        candidates = await provider.search(filters)
    except (ProviderUnavailable, OSError, TimeoutError) as exc:
        log.warning("Equipment reference search failed on %s: %s", provider.name, type(exc).__name__)
        return None
    for candidate in candidates[:6]:
        if candidate.year != listing.year or not candidate.source_url:
            continue
        if matching_equipment_listing(listing, candidate):
            return candidate
        if candidate.extra.get("details_fetched_at"):
            continue
        try:
            detail = await provider.get_listing_by_url(candidate.source_url)
        except (ProviderUnavailable, OSError, TimeoutError):
            continue
        if matching_equipment_listing(listing, detail):
            return detail
    return None


async def _find_reference(listing: CarListing, filters: CarSearchFilters) -> CarListing | None:
    """Даёт обеим площадкам общий срок и предпочитает доступный результат Авто.ру."""
    tasks = [
        asyncio.create_task(_reference_from(provider, listing, filters))
        for provider in (AutoRuProvider(), DromProvider())
    ]
    deadline = asyncio.get_running_loop().time() + REFERENCE_TIMEOUT_SECONDS
    try:
        for task in tasks:
            remaining = max(0.0, deadline - asyncio.get_running_loop().time())
            done, _ = await asyncio.wait({task}, timeout=remaining)
            if task in done and (candidate := task.result()) is not None:
                return candidate
        return None
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class PinnedTransport(httpx.AsyncBaseTransport):
    """Проверяет DNS и соединяется с проверенным IP, сохраняя проверку TLS имени сайта."""

    def __init__(self) -> None:
        """Создаёт внутренний HTTP-транспорт без доверия прокси."""
        self.transport = httpx.AsyncHTTPTransport(retries=0, trust_env=False)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Проверяет публичный адрес площадки и выполняет запрос."""
        host = request.url.host
        if host not in {"auto.ru", "auto.drom.ru"} or request.url.scheme != "https":
            raise httpx.RequestError("Недопустимый адрес площадки", request=request)
        records = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        ips = [ipaddress.ip_address(record[4][0]) for record in records]
        if not ips or any(not ip.is_global or ip.is_multicast for ip in ips):
            raise httpx.RequestError("Адрес площадки не является публичным", request=request)
        request.url = request.url.copy_with(host=str(ips[0]))
        request.headers["Host"] = host
        request.extensions["sni_hostname"] = host
        return await self.transport.handle_async_request(request)

    async def aclose(self) -> None:
        """Закрывает внутренний транспорт."""
        await self.transport.aclose()


class DirectListingProcessor:
    """Готовит КП по прямой ссылке с проверкой адреса и цены."""

    def __init__(
        self,
        *,
        pricing: OfferPricing | None = None,
        avito: AvitoProvider | None = None,
        cover_cache: CoverCache | None = None,
        reference_cache: Cache | None = None,
        analysis_cache: Cache | None = None,
    ) -> None:
        """Принимает адаптер Авито и кеши обложек и проверенного оснащения."""
        self._pricing = pricing
        self._avito = avito
        self.cover_cache = cover_cache
        self.reference_cache = reference_cache
        self.analysis_cache = analysis_cache

    async def read_listing(self, url: str) -> CarListing:
        """Читает только выбранное объявление, запрещая подмену карточки на площадке."""
        try:
            platform, canonical = resolve_link(url)
            listing = await self._load_listing(canonical, platform)
            if listing.source_url and resolve_link(listing.source_url) == (platform, canonical):
                return listing
        except InvalidListing as exc:
            raise QuoteError("Не удалось проверить выбранное объявление.") from exc
        raise QuoteError("Площадка вернула другое объявление.")

    async def _load_listing(self, canonical: str, platform: str) -> CarListing:
        """Загружает конкретную карточку и определяет, можно ли повторить запрос."""
        try:
            if platform == "avito":
                provider_avito = self._avito
                owns_provider = provider_avito is None
                if provider_avito is None:
                    provider_avito = AvitoProvider(get_settings())
                try:
                    return await provider_avito.get_listing_by_url(canonical)
                except InvalidListing as exc:
                    raise QuoteError("Не удалось подтвердить данные автомобиля на Авито") from exc
                finally:
                    if owns_provider:
                        await provider_avito.aclose()
            if platform == "auto_ru":
                records = await asyncio.get_running_loop().getaddrinfo(
                    "auto.ru", 443, type=socket.SOCK_STREAM
                )
                ips = [ipaddress.ip_address(record[4][0]) for record in records]
                if not ips or any(not ip.is_global or ip.is_multicast for ip in ips):
                    raise ProviderUnavailable("Auto.ru: недопустимый IP-адрес")
                provider = AutoRuProvider()
                page = await VisibleAutoRuLoader(pinned_ip=str(ips[0])).load(canonical)
                try:
                    listings = provider._parse_listings(
                        page.html if isinstance(page, AutoRuPage) else page,
                        page_url=canonical,
                        catalog_specs=page.catalog_specs if isinstance(page, AutoRuPage) else None,
                    )
                except AutoRuListingSold as exc:
                    raise QuoteError(
                        "Автомобиль уже продан. Для КП выберите другое объявление.",
                    ) from exc
                except InvalidListing as exc:
                    raise QuoteError(
                        "Не удалось прочитать данные автомобиля на Авто.ру. "
                        "Проверьте ссылку и доступность объявления.",
                    ) from exc
                listing = next((item for item in listings if item.source_url == canonical), None)
                if listing is None:
                    raise ProviderUnavailable("Auto.ru не вернул объявление по указанной ссылке")
                if isinstance(page, AutoRuPage) and page.catalog_equipment:
                    listing.extra["catalog_equipment"] = [*page.catalog_equipment]
                return listing
            drom_provider = DromProvider(transport=PinnedTransport(), require_active=True)
            return await drom_provider.get_listing_by_url(canonical)
        except DromListingClosed as exc:
            raise QuoteError(f"{exc}. Для КП выберите другое объявление.") from exc
        except OSError as exc:
            raise QuoteError("Не удалось определить адрес площадки", temporary=True) from exc
        except AvitoAccessRestricted as exc:
            if exc.status_code == 429:
                raise QuoteError(
                    "Авито временно ограничило запросы с адреса сервера (HTTP 429). "
                    "Повторите позже из истории.",
                ) from exc
            raise QuoteError(
                "Авито запросило проверку браузера или CAPTCHA. "
                "Повторите после восстановления доступа на сервере.",
            ) from exc
        except ProviderAccessRestricted as exc:
            raise QuoteError("Площадка ограничила доступ или запросила CAPTCHA") from exc
        except ProviderRequestRejected as exc:
            raise QuoteError("Объявление недоступно или удалено") from exc
        except ProviderUnavailable as exc:
            raise QuoteError(
                "Не удалось получить объявление: площадка недоступна или ограничила доступ",
                temporary=True,
            ) from exc

    async def _supplement_equipment(self, listing: CarListing) -> CarListing:
        """Ищет оснащение такой же версии; при отсутствии данных останавливает выпуск КП."""
        if len(proposal_features(listing)) >= MIN_PROPOSAL_FEATURES:
            return listing
        reference = await read_equipment_reference(self.reference_cache, listing)
        if reference is not None:
            combined = clean_equipment([*listing.equipment, *reference.features])
            if (
                len(proposal_features(listing.model_copy(update={"equipment": combined})))
                >= MIN_PROPOSAL_FEATURES
            ):
                log.info("Equipment supplemented from saved matching reference")
                return listing.model_copy(
                    update={
                        "equipment": combined,
                        "extra": {
                            **listing.extra,
                            "borrowed_equipment_source": reference.source_url,
                        },
                    }
                )
        if listing.year is None or not listing.extra.get("equipment_display"):
            raise QuoteError(
                "В объявлении недостаточно оснащения и не указана точная версия. "
                "Добавьте минимум четыре подтверждённые опции вручную."
            )
        filters = CarSearchFilters(
            brand=listing.brand,
            model=listing.model,
            year_from=listing.year,
            year_to=listing.year,
            limit=20,
        )
        candidate = await _find_reference(listing, filters)
        if candidate is not None:
            borrowed = [item.removesuffix(" (по каталогу)") for item in proposal_features(candidate)]
            return listing.model_copy(
                update={
                    "equipment": clean_equipment([*listing.equipment, *borrowed]),
                    "extra": {**listing.extra, "borrowed_equipment_source": candidate.source_url},
                },
            )
        raise QuoteError(
            "В объявлении недостаточно оснащения для КП. "
            "Добавьте минимум четыре подтверждённые опции вручную или повторите позже."
        )

    async def prepare(
        self,
        url: str,
        platform: str,
        *,
        manual_price_rub: Decimal | None = None,
        equipment: list[str] | None = None,
        branding: QuoteBranding = QuoteBranding.AST,
        include_company_details: bool = False,
        contacts: QuoteContacts | None = None,
        report_stage: ReportStage | None = None,
    ) -> PreparedQuote:
        """Загружает объявление, анализирует его и формирует PDF."""
        actual_platform, canonical = resolve_link(url)
        if actual_platform != platform:
            raise QuoteError("Площадка ссылки не совпадает с заявкой")
        listing = await self._load_listing(canonical, platform)
        if not listing.brand or not listing.model:
            raise QuoteError("В объявлении недостаточно данных об автомобиле")
        if manual_price_rub is None and (listing.price <= 0 or listing.currency != "RUB"):
            raise QuoteError("В объявлении недостаточно данных для расчёта КП")
        if report_stage is not None:
            await report_stage(QuoteStage.ANALYZING_LISTING)
        settings = get_settings()
        text_cache = gallery_cache = None
        if self.analysis_cache:
            text_cache = AnalysisCache(
                self.analysis_cache, settings.codex_text_model, settings.codex_text_reasoning_effort,
            )
            gallery_cache = AnalysisCache(
                self.analysis_cache, settings.codex_photo_model, settings.codex_photo_reasoning_effort,
            )
        try:
            listing, _ = await analyze_listing(listing, offer_client(settings), text_cache)
        except Exception:
            log.warning(
                "Codex listing analysis failed for %s; using parsed details",
                platform,
                exc_info=True,
            )
        if equipment:
            combined = clean_equipment([*equipment, *listing.equipment])
            try:
                combined = clean_equipment(
                    await normalize_equipment(combined, offer_client(get_settings()))
                )
            except Exception:
                log.warning(
                    "Equipment normalization failed for %s; using original options",
                    platform,
                    exc_info=True,
                )
            listing = listing.model_copy(update={"equipment": combined})
        if report_stage is not None:
            await report_stage(QuoteStage.PREPARING_PHOTOS)
        candidate = OfferCandidate(listing, listing_vat(listing), Decimal(0))
        price = manual_price_rub
        if price is None:
            pricing = self._pricing or OfferPricing()
            price = final_price(candidate, pricing.offer_vat_rate, pricing.markup)
        photos = await prepare_reviewed_photos(
            listing.photos,
            photo_client(get_settings()),
            self.cover_cache if platform == "avito" else None,
            cache=gallery_cache,
        )
        if not photos or not photos[0]:
            raise QuoteError("Не удалось подобрать основное фото автомобиля для обложки КП")
        listing = await self._supplement_equipment(listing)
        candidate = OfferCandidate(listing, listing_vat(listing), Decimal(0))
        if report_stage is not None:
            await report_stage(QuoteStage.CREATING_PDF)
        content = await asyncio.to_thread(
            render_offer,
            candidate,
            price,
            photos,
            fixed_price=manual_price_rub is not None,
            branding=branding,
            include_company_details=include_company_details,
            contacts=contacts,
        )
        return PreparedQuote(content, VehicleInfo(listing.brand, listing.model, listing.year))
