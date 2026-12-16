"""Получение объявления с проверкой адреса площадки."""

import asyncio
import ipaddress
import logging
import os
import socket
from decimal import Decimal

import httpx

from app.core.config import get_settings
from app.documents.offer import render_offer
from app.domain.errors import InvalidListing
from app.domain.quote_contacts import QuoteContacts
from app.domain.schemas import CarListing
from app.llm.equipment import clean_equipment, normalize_equipment
from app.llm.leasing import leasing_client, photo_client
from app.llm.listing_analysis import analyze_listing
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
from app.quotes.ports import ReportStage
from app.services.cover_cache import CoverCache
from app.services.leasing_selection import LeasingCandidate, final_price, listing_vat
from app.services.photo_review import prepare_reviewed_photos

log = logging.getLogger(__name__)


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
        avito: AvitoProvider | None = None,
        cover_cache: CoverCache | None = None,
    ) -> None:
        """Принимает адаптер Авито и кеш проверенных обложек."""
        self._avito = avito
        self.cover_cache = cover_cache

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
        try:
            listing, _ = await analyze_listing(listing, leasing_client(get_settings()))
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
                    await normalize_equipment(combined, leasing_client(get_settings()))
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
        candidate = LeasingCandidate(listing, listing_vat(listing), Decimal(0))
        price = manual_price_rub
        if price is None:
            price = final_price(
                candidate,
                Decimal(os.getenv("LEASING_VAT_RATE", "0.22")),
                Decimal(os.getenv("LEASING_MARKUP_RUB", "0")),
            )
        photos = await prepare_reviewed_photos(
            listing.photos,
            photo_client(get_settings()),
            self.cover_cache if platform == "avito" else None,
        )
        if not photos or not photos[0]:
            raise QuoteError("Не удалось подобрать основное фото автомобиля для обложки КП")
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
