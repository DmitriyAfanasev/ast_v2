"""Получение объявления с проверкой адреса площадки."""

import asyncio
import ipaddress
import logging
import socket
from contextlib import aclosing
from dataclasses import dataclass
from decimal import Decimal

import httpx

from app.core.config import OfferPricing, Settings, get_settings
from app.documents.offer import render_offer
from app.domain.errors import InvalidListing
from app.domain.schemas import CarListing
from app.llm.equipment import normalize_equipment
from app.llm.listing_analysis import analyze_listing
from app.llm.vehicle_request import offer_client, photo_client
from app.offers.equipment import catalog_features
from app.offers.location import ReadAvitoListing
from app.offers.models import OfferCandidate
from app.offers.ports import ImageReviewer, StructuredClient
from app.offers.selection.pricing import final_price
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
from app.quotes.models import QuoteError
from app.quotes.ports import Cache
from app.quotes.scenarios.equipment import (
    CatalogEquipment,
    CatalogUnavailable,
    SupplementEquipment,
    find_reference,
)
from app.quotes.scenarios.prepare_from_url import PrepareFromUrl
from app.services.base_equipment import base_equipment
from app.services.cover_cache import CoverCache
from app.services.equipment_reference_cache import (
    read_equipment_reference,
    save_equipment_reference,
)
from app.services.photo_review import prepare_reviewed_photos
from app.services.result_cache import AnalysisCaches

log = logging.getLogger(__name__)


REFERENCE_TIMEOUT_SECONDS = 25.0


async def _search_reference(listing: CarListing) -> CarListing | None:
    """Ограничивает состояние провайдера одним поиском и изолирует сбои отдельных карточек.

    :param listing: Карточка объявления.
    :returns: Карточка объявления, если есть, иначе None.
    """
    provider = AutoRuProvider()

    async def detail(url: str) -> CarListing | None:
        """Пропускает недоступную карточку, сохраняя остальные результаты выдачи.

        :param url: Адрес ресурса.
        :returns: Карточка объявления, если есть, иначе None.
        """
        try:
            return await provider.get_listing_by_url(url)
        except (ProviderUnavailable, OSError, InvalidListing, httpx.HTTPError):
            return None

    try:
        return await find_reference(listing, provider.search, detail)
    except (ProviderUnavailable, OSError, InvalidListing, httpx.HTTPError) as exc:
        log.warning(
            "Equipment reference search failed on %s: %s",
            provider.name,
            type(exc).__name__,
        )
        return None


class PinnedTransport(httpx.AsyncBaseTransport):
    """Проверяет DNS и соединяется с проверенным IP, сохраняя проверку TLS имени сайта.

    :ivar transport: Транспорт запросов площадки.
    """

    def __init__(self) -> None:
        """Создаёт внутренний HTTP-транспорт без доверия прокси."""
        self.transport = httpx.AsyncHTTPTransport(retries=0, trust_env=False)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Проверяет публичный адрес площадки и выполняет запрос.

        :param request: Исходящий HTTP-запрос.
        :returns: Ответ удалённого сервера.
        :raises httpx.RequestError: Не удалось выполнить сетевой запрос.
        """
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


class ListingLoader:
    """Загружает карточку с изоляцией особенностей каждой площадки.

    :ivar _read_avito: Загрузка оригинальной карточки Авито.
    """

    def __init__(self, read_avito: ReadAvitoListing) -> None:
        """Принимает загрузчик с управляемым снаружи браузером Авито.

        :param read_avito: Загрузка оригинальной карточки Авито.
        """
        self._read_avito = read_avito

    async def _avito_listing(self, canonical: str) -> CarListing:
        """Преобразует отказ проверки объявления в ошибку заявки без повтора.

        :param canonical: Каноническая ссылка объявления.
        :returns: Карточка автомобиля с данными источника.
        :raises QuoteError: Не удалось подтвердить данные автомобиля на Авито.
        """
        try:
            return await self._read_avito(canonical)
        except InvalidListing as exc:
            raise QuoteError("Не удалось подтвердить данные автомобиля на Авито") from exc

    async def _auto_ru_listing(self, canonical: str) -> CarListing:
        """Загружает карточку с закреплением проверенного IP-адреса.

        :param canonical: Каноническая ссылка объявления.
        :returns: Карточка автомобиля с данными источника.
        :raises ProviderUnavailable: Площадка не вернула пригодный ответ.
        :raises QuoteError: Машина продана или полученная карточка непригодна для КП.
        """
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

    async def __call__(self, canonical: str, platform: str) -> CarListing:
        """Загружает конкретную карточку и определяет, можно ли повторить запрос.

        :param canonical: Каноническая ссылка объявления.
        :param platform: Площадка объявления.
        :returns: Карточка автомобиля с данными источника.
        :raises QuoteError: Объявление недоступно или не прошло проверку площадки.
        """
        try:
            if platform == "avito":
                return await self._avito_listing(canonical)
            if platform == "auto_ru":
                return await self._auto_ru_listing(canonical)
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


def equipment_supplement(reference_cache: Cache | None = None) -> SupplementEquipment:
    """Собирает источники оснащения и предел ожидания каталога в секундах.

    :param reference_cache: Кэш оснащения аналогичной версии.
    :returns: Сценарий уточнения оснащения.
    """

    async def lookup(listing: CarListing) -> CatalogEquipment | None:
        """При промахе кэша ищет каталог на площадке и сохраняет проверенную версию.

        :param listing: Карточка объявления.
        :returns: Оснащение из каталога, если есть, иначе None.
        :raises CatalogUnavailable: Каталог недоступен.
        """
        try:
            reference = await read_equipment_reference(reference_cache, listing)
            if reference is not None:
                return CatalogEquipment(reference.features, reference.source_url)
            candidate = await _search_reference(listing)
            if candidate is None:
                return None
            result = CatalogEquipment(catalog_features(candidate), candidate.source_url or "")
            await save_equipment_reference(reference_cache, candidate)
            return result
        except (OSError, ProviderUnavailable, InvalidListing, httpx.HTTPError) as exc:
            raise CatalogUnavailable(type(exc).__name__) from exc

    return SupplementEquipment(
        catalog=lookup,
        standard=base_equipment,
        timeout_seconds=REFERENCE_TIMEOUT_SECONDS,
    )


@dataclass(frozen=True)
class QuoteClients:
    """Объединяет независимые клиенты анализа текста и проверки фотографий.

    :ivar text: Клиент анализа текста объявления.
    :ivar photos: Клиент проверки и ретуши фотографий.
    """

    text: StructuredClient
    photos: ImageReviewer


def build_direct_quote(
    *,
    settings: Settings | None = None,
    clients: QuoteClients | None = None,
    pricing: OfferPricing | None = None,
    avito: AvitoProvider | None = None,
    cover_cache: CoverCache | None = None,
    reference_cache: Cache | None = None,
    analysis_cache: Cache | None = None,
) -> PrepareFromUrl:
    """Связывает сценарий КП с адаптерами конкретного процесса.

    :param settings: Настройки текущего процесса.
    :param clients: Клиенты внешних сервисов.
    :param pricing: Параметры расчёта цены.
    :param avito: Клиент площадки Авито.
    :param cover_cache: Кэш проверенных обложек.
    :param reference_cache: Кэш оснащения аналогичной версии.
    :param analysis_cache: Кэш анализа объявлений.
    :returns: Сценарий подготовки КП по ссылке.
    """
    settings = settings or get_settings()
    clients = clients or QuoteClients(offer_client(settings), photo_client(settings))
    caches = AnalysisCaches.for_models(settings, analysis_cache)

    async def read_once(url: str) -> CarListing:
        """Закрывает разовый браузер при самостоятельном запуске без контейнера.

        :param url: Адрес ресурса.
        :returns: Карточка автомобиля с данными источника.
        """
        async with aclosing(AvitoProvider(settings)) as provider:
            return await provider.get_listing_by_url(url)

    async def analyze(car: CarListing) -> CarListing:
        """Уточняет характеристики по описанию продавца.

        :param car: Карточка автомобиля.
        :returns: Карточка автомобиля с данными источника.
        """
        result, _ = await analyze_listing(car, clients.text, caches.text)
        return result

    async def review(car: CarListing) -> list[bytes | None]:
        """Использует кэш обложки только для Авито.

        :param car: Карточка автомобиля.
        :returns: Снимки по позициям или None при ошибке загрузки.
        """
        return await prepare_reviewed_photos(
            car.photos,
            clients.photos,
            cover_cache if car.source == "avito" else None,
            cache=caches.photos,
        )

    def price(candidate: OfferCandidate) -> Decimal:
        """Применяет настройки наценки только при автоматическом расчёте.

        :param candidate: Кандидат для подготовки КП.
        :returns: Цена предложения.
        """
        policy = pricing or OfferPricing()
        return final_price(candidate, policy.offer_vat_rate, policy.markup)

    return PrepareFromUrl(
        load=ListingLoader(avito.get_listing_by_url if avito is not None else read_once),
        analyze=analyze,
        normalize=lambda values: normalize_equipment(values, clients.text),
        supplement=equipment_supplement(reference_cache),
        review=review,
        price=price,
        render=render_offer,
    )
