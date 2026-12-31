"""Регрессии добора оснащения для КП по прямой ссылке."""

import asyncio
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from app.documents.edit_equipment import edit_equipment, read_equipment
from app.documents.offer import proposal_features, render_offer
from app.domain.offer_calculation import VatStatus
from app.domain.schemas import CarListing
from app.infra.file_cache import FileCache
from app.infra.listings import build_direct_quote, equipment_supplement
from app.offers.equipment import matching_equipment_listing
from app.offers.models import OfferCandidate
from app.services.equipment_reference_cache import save_equipment_reference
from PIL import Image
from pypdf import PdfReader


def car(**updates: object) -> CarListing:
    """Создаёт объявление с известной версией для проверок сравнения."""
    listing = CarListing(
        source="drom",
        external_id="12345678",
        source_url="https://auto.drom.ru/volkswagen/teramont/12345678.html",
        brand="Volkswagen",
        model="Teramont Pro",
        year=2026,
        price=Decimal(8_052_000),
        currency="RUB",
        country="RU",
        engine_volume_cm3=1984,
        power_hp=Decimal(272),
        fuel_type="petrol",
        extra={"equipment_display": "Peak"},
        equipment=["Комбинированная кожа"],
    )
    return listing.model_copy(update=updates)


def catalog_reference() -> CarListing:
    """Разделяет каталог версии и дооснащение продавца для проверки источника."""
    return car(
        source="auto_ru",
        external_id="99999999",
        source_url="https://auto.ru/cars/used/sale/volkswagen/teramont/99999999-abcdef12/",
        equipment=["Опция продавца"],
        extra={
            "equipment_display": "Peak",
            "catalog_equipment": [
                "Климат-контроль",
                "Камера заднего вида",
                "Подогрев сидений",
                "Панорама",
            ],
        },
    )


def test_reference_must_have_same_trim_year_and_engine() -> None:
    """Не переносит опции с другой версии, года или двигателя."""
    reference = catalog_reference()
    assert matching_equipment_listing(car(), reference)
    assert not matching_equipment_listing(car(power_hp=None), reference)
    assert not matching_equipment_listing(
        car(),
        reference.model_copy(
            update={
                "extra": {"equipment_display": "Peak"},
                "equipment": ["Панорама", "Массаж", "Подогрев сидений", "Круиз-контроль"],
            },
        ),
    )
    assert not matching_equipment_listing(car(), reference.model_copy(update={"year": 2025}))
    assert not matching_equipment_listing(
        car(),
        reference.model_copy(update={"extra": {**reference.extra, "equipment_display": "Pro"}}),
    )
    assert not matching_equipment_listing(
        car(), reference.model_copy(update={"power_hp": Decimal(220)})
    )


@pytest.mark.asyncio
async def test_sparse_direct_quote_borrows_labeled_equipment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Дополняет одну опцию проверенным объявлением той же версии."""
    reference = catalog_reference()
    provider = Mock(name="auto_ru", search=AsyncMock(return_value=[reference]))
    monkeypatch.setattr("app.infra.listings.AutoRuProvider", Mock(return_value=provider))
    enriched = await equipment_supplement()(car())
    assert len(proposal_features(enriched)) >= 4
    assert enriched.extra["borrowed_equipment_source"] == reference.source_url
    assert "Опция продавца" not in proposal_features(enriched)
    assert "Комбинированная кожа" in proposal_features(enriched)


@pytest.mark.asyncio
async def test_reference_search_opens_card_when_search_has_no_trim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Проверяет комплектацию в подробной карточке, если выдача её не содержит."""
    reference = catalog_reference()
    summary = reference.model_copy(update={"extra": {}, "equipment": []})
    unavailable = summary.model_copy(
        update={"source_url": "https://auto.ru/cars/used/sale/vw/teramont/11111111-abcdef12/"},
    )

    async def detail(url: str) -> CarListing:
        """Возвращает только вторую карточку, первая временно недоступна."""
        if url != reference.source_url:
            raise OSError
        return reference

    provider = Mock(
        name="auto_ru",
        search=AsyncMock(return_value=[unavailable, summary]),
        get_listing_by_url=detail,
    )
    monkeypatch.setattr("app.infra.listings.AutoRuProvider", Mock(return_value=provider))
    enriched = await equipment_supplement()(car())
    assert len(proposal_features(enriched)) >= 4
    assert enriched.extra["borrowed_equipment_source"] == reference.source_url


@pytest.mark.asyncio
async def test_sparse_direct_quote_without_matching_trim_uses_specs() -> None:
    """Без версии и оснащения печатает характеристики и разрешает добавить опции позже."""
    listing = await equipment_supplement()(car(extra={}, equipment=[]))
    photo = BytesIO()
    Image.new("RGB", (40, 40), "gray").save(photo, "JPEG")
    pdf = render_offer(
        OfferCandidate(listing, VatStatus.UNKNOWN, Decimal(0)),
        listing.price,
        [photo.getvalue()],
    )
    text = " ".join(PdfReader(BytesIO(pdf)).pages[0].extract_text().split()).lower()
    assert "технические характеристики" in text and "272 л.с." in text
    assert read_equipment(pdf)[0] == []
    updated = edit_equipment(pdf, ["Подогрев руля"])
    assert read_equipment(updated)[0] == ["Подогрев руля"]
    assert (
        "технические характеристики"
        not in PdfReader(BytesIO(updated)).pages[0].extract_text().lower()
    )


@pytest.mark.asyncio
async def test_base_equipment_requires_verified_market_and_generation() -> None:
    """Не переносит базу с другого рынка или поколения даже для того же года."""
    supplement = equipment_supplement()
    for market, generation, expected in (
        ("Германия", "G65", True),
        ("Германия", "G05", False),
        ("", "G65", False),
    ):
        listing = car(
            brand="BMW",
            model="X5",
            equipment=[],
            extra={"attributes": {"Рынок": market, "Поколение": generation}},
        )
        result = await supplement(listing)
        assert bool(proposal_features(result)) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_checked_equipment_is_reused_after_worker_restart(
    legacy: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Использует постоянный запасной список до новых сетевых запросов."""
    monkeypatch.setattr("app.infra.listings.AutoRuProvider", lambda: pytest.fail("Запрос к сети"))
    cache = FileCache(tmp_path)
    reference = catalog_reference()
    if legacy:
        await cache.set(
            "equipment-catalog-v3:2c08c28b6e999093770389855b78fe69c3aefc2b630916cf1b6f3400befdf1fb",
            (
                '{"source_url":"https://auto.ru/cars/used/sale/volkswagen/teramont/99999999-abcdef12/",'
                '"features":["Климат-контроль","Камера заднего вида","Подогрев сидений","Панорама"]}'
            ).encode(),
            3600,
        )
    else:
        await save_equipment_reference(cache, reference)
    enriched = await equipment_supplement(FileCache(tmp_path))(car())
    assert len(proposal_features(enriched)) >= 4
    assert enriched.extra["borrowed_equipment_source"] == reference.source_url


def test_borrowed_equipment_is_labeled_in_pdf() -> None:
    """Показывает в клиентском КП, что опции аналогичной машины требуют сверки."""
    photo = BytesIO()
    Image.new("RGB", (40, 40), "gray").save(photo, "JPEG")
    listing = car(
        equipment=["Климат-контроль", "Камера заднего вида", "Подогрев сидений", "Панорама"],
        extra={
            "equipment_display": "Peak",
            "borrowed_equipment_source": "https://auto.ru/cars/used/sale/volkswagen/teramont/99999999-abcdef12/",
        },
    )
    pdf = render_offer(
        OfferCandidate(listing, VatStatus.UNKNOWN, Decimal(0)),
        Decimal(8_052_000),
        [photo.getvalue()],
    )
    text = " ".join(page.extract_text() for page in PdfReader(BytesIO(pdf)).pages)
    assert "Оснащение аналогичной версии" in text


async def test_slow_catalog_keeps_own_equipment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Поиск идёт во время проверки фото, а его таймаут не блокирует выпуск КП."""
    listing = car()
    photo = BytesIO()
    Image.new("RGB", (40, 40), "gray").save(photo, "JPEG")
    searching = asyncio.Event()
    checking = asyncio.Event()

    async def stalled(filters: object) -> None:
        """Ожидает отмены после начала проверки фото."""
        searching.set()
        await checking.wait()
        await asyncio.Event().wait()

    async def photos(*args: object, **kwargs: object) -> list[bytes]:
        """Проверяет пересечение обработки фото и работы с каталогом."""
        checking.set()
        await asyncio.wait_for(searching.wait(), timeout=1)
        return [photo.getvalue()]

    monkeypatch.setattr("app.infra.listings.offer_client", Mock())
    monkeypatch.setattr("app.infra.listings.photo_client", Mock())
    monkeypatch.setattr(
        "app.infra.listings.analyze_listing", AsyncMock(return_value=(listing, None))
    )
    monkeypatch.setattr("app.infra.listings.prepare_reviewed_photos", photos)
    monkeypatch.setattr("app.infra.listings.REFERENCE_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr("app.infra.listings.AutoRuProvider", lambda: Mock(search=stalled))
    assert listing.source_url
    processor = build_direct_quote()
    processor.load = AsyncMock(return_value=listing)
    prepared = await processor.prepare(listing.source_url, "drom", manual_price_rub=listing.price)
    assert read_equipment(prepared.content)[0] == ["Комбинированная кожа"]
