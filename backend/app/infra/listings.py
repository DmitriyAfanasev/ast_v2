"""Получение объявления с проверкой адреса площадки."""

import asyncio
import ipaddress
import logging
import os
import socket
from decimal import Decimal
from urllib.parse import urlsplit

import httpx

from app.core.config import get_settings
from app.domain.errors import InvalidListing
from app.domain.urls import validate_public_url
from app.llm.leasing import leasing_client, photo_client
from app.llm.listing_analysis import analyze_listing, listing_source_text
from app.parsers.auto_ru import validate_listing_url as auto_url
from app.parsers.drom import validate_listing_url as drom_url
from app.providers.auto_ru import AutoRuProvider
from app.providers.base import (
    ProviderAccessRestricted,
    ProviderRequestRejected,
    ProviderUnavailable,
)
from app.providers.drom import DromProvider
from app.providers.playwright_pages import AutoRuPage, VisibleAutoRuLoader
from app.quotes.models import PreparedQuote, QuoteError, QuoteStage, VehicleInfo
from app.quotes.ports import ReportStage
from app.services.leasing_selection import LeasingCandidate, explicit_price_vat, final_price
from app.services.leasing_workflow import render_offer
from app.services.photo_review import prepare_reviewed_photos

log = logging.getLogger(__name__)


def resolve_link(url: str) -> tuple[str, str]:
    try:
        host = urlsplit(validate_public_url(url)).hostname or ""
    except InvalidListing as exc:
        raise ValueError("Укажите корректную HTTPS-ссылку на объявление Auto.ru или Дрома.") from exc
    if host == "auto.ru":
        platform, name, validate = "auto_ru", "Auto.ru", auto_url
    elif host == "drom.ru" or host.endswith(".drom.ru"):
        platform, name, validate = "drom", "Дром", drom_url
    else:
        raise ValueError("Поддерживаются объявления Auto.ru и Дрома.")
    try:
        return platform, validate(url)
    except InvalidListing as exc:
        raise ValueError(
            f"Откройте объявление конкретного автомобиля на площадке «{name}» "
            "и скопируйте ссылку из адресной строки."
        ) from exc


class PinnedTransport(httpx.AsyncBaseTransport):
    """Проверяет DNS и соединяется с проверенным IP, сохраняя проверку TLS имени сайта."""

    def __init__(self):
        self.transport = httpx.AsyncHTTPTransport(retries=0, trust_env=False)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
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

    async def aclose(self):
        await self.transport.aclose()


class DirectListingProcessor:
    async def prepare(
        self, url: str, platform: str, *, manual_price_rub: Decimal | None = None,
        report_stage: ReportStage | None = None,
    ) -> PreparedQuote:
        actual_platform, canonical = resolve_link(url)
        if actual_platform != platform:
            raise QuoteError("Площадка ссылки не совпадает с заявкой")
        try:
            if platform == "auto_ru":
                records = await asyncio.get_running_loop().getaddrinfo(
                    "auto.ru", 443, type=socket.SOCK_STREAM
                )
                ips = [ipaddress.ip_address(record[4][0]) for record in records]
                if not ips or any(not ip.is_global or ip.is_multicast for ip in ips):
                    raise ProviderUnavailable("Auto.ru: недопустимый IP-адрес")
                provider = AutoRuProvider()
                page = await VisibleAutoRuLoader(pinned_ip=str(ips[0])).load(canonical)
                listings = provider._parse_listings(
                    page.html if isinstance(page, AutoRuPage) else page, page_url=canonical,
                    catalog_specs=page.catalog_specs if isinstance(page, AutoRuPage) else None,
                )
                listing = next((item for item in listings if item.source_url == canonical), None)
                if listing is None:
                    raise ProviderUnavailable("Auto.ru не вернул объявление по указанной ссылке")
            else:
                drom_provider = DromProvider(transport=PinnedTransport())
                listing = await drom_provider.get_listing_by_url(canonical)
        except OSError as exc:
            raise QuoteError("Не удалось определить адрес площадки", temporary=True) from exc
        except ProviderAccessRestricted as exc:
            raise QuoteError("Площадка ограничила доступ или запросила CAPTCHA") from exc
        except ProviderRequestRejected as exc:
            raise QuoteError("Объявление недоступно или удалено") from exc
        except ProviderUnavailable as exc:
            raise QuoteError(
                "Не удалось получить объявление: площадка недоступна или ограничила доступ",
                temporary=True,
            ) from exc
        if not listing.brand or not listing.model:
            raise QuoteError("В объявлении недостаточно данных об автомобиле")
        if manual_price_rub is None and (listing.price <= 0 or listing.currency != "RUB"):
            raise QuoteError("В объявлении недостаточно данных для расчёта КП")
        if report_stage is not None:
            await report_stage(QuoteStage.ANALYZING_LISTING)
        try:
            listing, vat = await analyze_listing(listing, leasing_client(get_settings()))
        except Exception:
            log.warning("Codex listing analysis failed for %s; using parsed details", platform,
                        exc_info=True)
            vat, _ = explicit_price_vat(listing_source_text(listing))
        if report_stage is not None:
            await report_stage(QuoteStage.PREPARING_PHOTOS)
        candidate = LeasingCandidate(listing, vat, Decimal(0))
        price = manual_price_rub
        if price is None:
            price = final_price(
                candidate,
                Decimal(os.getenv("LEASING_VAT_RATE", "0.22")),
                Decimal(os.getenv("LEASING_MARKUP_RUB", "0")),
            )
        photos = await prepare_reviewed_photos(listing.photos, photo_client(get_settings()))
        if report_stage is not None:
            await report_stage(QuoteStage.CREATING_PDF)
        content = await asyncio.to_thread(
            render_offer, candidate, price, photos, fixed_price=manual_price_rub is not None
        )
        return PreparedQuote(content, VehicleInfo(listing.brand, listing.model, listing.year))

