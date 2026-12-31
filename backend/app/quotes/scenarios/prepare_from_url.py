"""Проверка выбранной карточки и выпуск КП по ссылке."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from time import monotonic
from typing import Protocol

from app.domain.equipment import clean_equipment
from app.domain.errors import InvalidListing
from app.domain.quote_contacts import QuoteContacts
from app.domain.schemas import CarListing
from app.offers.models import OfferCandidate
from app.offers.selection.vat import listing_vat
from app.quotes.links import resolve_link
from app.quotes.models import PreparedQuote, QuoteBranding, QuoteError, QuoteStage, VehicleInfo
from app.quotes.ports import ReportStage

log = logging.getLogger(__name__)
type LoadListing = Callable[[str, str], Awaitable[CarListing]]
type EnrichListing = Callable[[CarListing], Awaitable[CarListing]]


class RenderQuote(Protocol):
    """Формирует PDF по подтверждённым данным и настройкам менеджера."""

    def __call__(
        self,
        candidate: OfferCandidate,
        total: Decimal,
        images: list[bytes | None],
        *,
        fixed_price: bool,
        branding: QuoteBranding,
        include_company_details: bool,
        contacts: QuoteContacts | None,
    ) -> bytes:
        """Возвращает готовый PDF.

        :param candidate: Кандидат для подготовки КП.
        :param total: Итоговая стоимость в рублях.
        :param images: Снимки в порядке обработки.
        :param fixed_price: Задана ли цена вручную.
        :param branding: Вариант оформления КП.
        :param include_company_details: Добавлять ли страницу с реквизитами компании.
        :param contacts: Контакты менеджера или None без персональных данных.
        :returns: Готовый документ КП в формате PDF.
        """
        ...


@dataclass(frozen=True)
class QuoteMaterials:
    """Объединяет проверенную галерею и карточку с дополненным оснащением.

    :ivar listing: Карточка объявления.
    :ivar photos: Снимки по позициям галереи или None для отсутствующих.
    """

    listing: CarListing
    photos: list[bytes | None]


@dataclass
class ReadSelectedListing:
    """Проверяет идентичность выбранного объявления при ручном подборе.

    :ivar load: Загрузка объявления по канонической ссылке и площадке.
    """

    load: LoadListing

    async def read_listing(self, url: str) -> CarListing:
        """Читает только выбранное объявление, запрещая подмену карточки на площадке.

        :param url: Ссылка на выбранное объявление.
        :returns: Карточка автомобиля с данными источника.
        :raises QuoteError: Невозможно подтвердить, что загружено выбранное объявление.
        """
        try:
            platform, canonical = resolve_link(url)
            listing = await self.load(canonical, platform)
            if listing.source_url and resolve_link(listing.source_url) == (platform, canonical):
                return listing
        except InvalidListing as exc:
            raise QuoteError("Не удалось проверить выбранное объявление.") from exc
        raise QuoteError("Площадка вернула другое объявление.")


@dataclass
class PrepareFromUrl:
    """Организует подготовку документа без доступа к транспорту площадок и клиентам моделей.

    :ivar load: Загрузка объявления по канонической ссылке и площадке.
    :ivar analyze: Операция анализа объявления.
    :ivar normalize: Нормализация данных.
    :ivar supplement: Дополнение данных.
    :ivar review: Результат проверки.
    :ivar price: Расчёт цены кандидата.
    :ivar render: Формирование PDF.
    """

    load: LoadListing
    analyze: EnrichListing
    normalize: Callable[[list[str]], Awaitable[list[str]]]
    supplement: EnrichListing
    review: Callable[[CarListing], Awaitable[list[bytes | None]]]
    price: Callable[[OfferCandidate], Decimal]
    render: RenderQuote

    async def enrich(self, listing: CarListing, equipment: list[str] | None) -> CarListing:
        """Сохраняет исходные данные при отказе анализа или нормализации.

        :param listing: Карточка объявления.
        :param equipment: Опции оснащения автомобиля.
        :returns: Карточка автомобиля с данными источника.
        """
        # Оба необязательных задания изолированы. При сбое сохраняем исходные данные.
        platform = listing.source
        try:
            listing = await self.analyze(listing)
        except Exception:
            log.warning(
                "Codex listing analysis failed for %s; using parsed details",
                platform,
                exc_info=True,
            )
        if equipment:
            combined = clean_equipment([*equipment, *listing.equipment])
            try:
                combined = clean_equipment(await self.normalize(combined))
            except Exception:
                log.warning(
                    "Equipment normalization failed for %s; using original options",
                    platform,
                    exc_info=True,
                )
            listing = listing.model_copy(update={"equipment": combined})
        return listing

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
        """Загружает объявление, анализирует его и формирует PDF.

        :param url: Ссылка на выбранное объявление.
        :param platform: Площадка объявления.
        :param manual_price_rub: Цена менеджера в рублях или None для расчёта.
        :param equipment: Опции оснащения автомобиля.
        :param branding: Вариант оформления КП.
        :param include_company_details: Добавлять ли страницу с реквизитами компании.
        :param contacts: Контакты менеджера или None без персональных данных.
        :param report_stage: Сохранение текущего этапа обработки.
        :returns: Подготовленные данные и документ КП.
        :raises QuoteError: Площадка не совпадает с заявкой или данных недостаточно для расчёта.
        """
        actual_platform, canonical = resolve_link(url)
        if actual_platform != platform:
            raise QuoteError("Площадка ссылки не совпадает с заявкой")
        listing = await self.load(canonical, platform)
        if not listing.brand or not listing.model:
            raise QuoteError("В объявлении недостаточно данных об автомобиле")
        vehicle = VehicleInfo(listing.brand, listing.model, listing.year)
        if report_stage is not None:
            await report_stage(QuoteStage.ANALYZING_LISTING, vehicle)
        if manual_price_rub is None and (listing.price <= 0 or listing.currency != "RUB"):
            raise QuoteError("В объявлении недостаточно данных для расчёта КП")
        listing = await self.enrich(listing, equipment)
        price = manual_price_rub
        if price is None:
            price = self.price(OfferCandidate(listing, listing_vat(listing), Decimal(0)))
        materials = await self._prepare_materials(listing, report_stage)
        listing = materials.listing
        candidate = OfferCandidate(listing, listing_vat(listing), Decimal(0))
        content = await asyncio.to_thread(
            self.render,
            candidate,
            price,
            materials.photos,
            fixed_price=manual_price_rub is not None,
            branding=branding,
            include_company_details=include_company_details,
            contacts=contacts,
        )
        return PreparedQuote(content, VehicleInfo(listing.brand, listing.model, listing.year))

    async def _prepare_materials(
        self,
        listing: CarListing,
        report_stage: ReportStage | None,
    ) -> QuoteMaterials:
        """Совмещает поиск каталога и подготовку фото, отменяя поиск при отказе обложки.

        :param listing: Карточка объявления.
        :param report_stage: Сохранение текущего этапа обработки.
        :returns: Данные для подготовки документа.
        :raises QuoteError: Не удалось подобрать основное фото автомобиля для обложки КП.
        """
        if report_stage is not None:
            await report_stage(QuoteStage.PREPARING_PHOTOS)
        supplement = asyncio.ensure_future(self.supplement(listing))
        started = monotonic()
        seconds = None
        stage = QuoteStage.PREPARING_PHOTOS
        try:
            photos = await self.review(listing)
            seconds = int(monotonic() - started)
            if not photos or not photos[0]:
                raise QuoteError("Не удалось подобрать основное фото автомобиля для обложки КП")
            enriched = await supplement
            stage = QuoteStage.CREATING_PDF
            return QuoteMaterials(enriched, photos)
        finally:
            if seconds is None:
                seconds = int(monotonic() - started)
            supplement.cancel()
            await asyncio.gather(supplement, return_exceptions=True)
            if report_stage is not None:
                await report_stage(stage, photo_seconds=seconds)
