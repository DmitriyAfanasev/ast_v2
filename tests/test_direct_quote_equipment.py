"""Регрессии добора оснащения для КП по прямой ссылке."""

import asyncio
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from app.documents.offer import proposal_features, render_offer
from app.domain.schemas import CarListing
from app.infra.file_cache import FileCache
from app.infra.listings import DirectListingProcessor
from app.quotes.models import QuoteError
from app.services.equipment_enrichment import matching_equipment_listing
from app.services.equipment_reference_cache import save_equipment_reference
from app.services.leasing_selection import LeasingCandidate, VatStatus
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


def test_reference_must_have_same_trim_year_and_engine() -> None:
    """Не переносит опции с другой версии, года или двигателя."""
    reference = car(
        source="auto_ru",
        external_id="99999999",
        equipment=["Климат-контроль", "Камера заднего вида", "Подогрев сидений", "Панорама"],
    )
    assert matching_equipment_listing(car(), reference)
    assert not matching_equipment_listing(car(), reference.model_copy(update={"year": 2025}))
    assert not matching_equipment_listing(
        car(), reference.model_copy(update={"extra": {"equipment_display": "Pro"}})
    )
    assert not matching_equipment_listing(
        car(), reference.model_copy(update={"power_hp": Decimal(220)})
    )


@pytest.mark.asyncio
async def test_sparse_direct_quote_borrows_labeled_equipment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Дополняет одну опцию проверенным объявлением той же версии."""
    reference = car(
        source="auto_ru",
        external_id="99999999",
        source_url="https://auto.ru/cars/used/sale/volkswagen/teramont/99999999-abcdef12/",
        equipment=["Климат-контроль", "Камера заднего вида", "Подогрев сидений", "Панорама"],
    )
    provider = Mock(name="auto_ru", search=AsyncMock(return_value=[reference]))
    monkeypatch.setattr("app.infra.listings.AutoRuProvider", Mock(return_value=provider))
    monkeypatch.setattr(
        "app.infra.listings.DromProvider", lambda: Mock(search=AsyncMock(return_value=[])),
    )
    enriched = await DirectListingProcessor()._supplement_equipment(car())
    assert len(proposal_features(enriched)) >= 4
    assert enriched.extra["borrowed_equipment_source"] == reference.source_url
    provider.search.assert_awaited_once()


@pytest.mark.asyncio
async def test_reference_search_opens_card_when_search_has_no_trim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Проверяет комплектацию в подробной карточке, если выдача её не содержит."""
    reference = car(
        source="auto_ru",
        external_id="99999999",
        source_url="https://auto.ru/cars/used/sale/volkswagen/teramont/99999999-abcdef12/",
        equipment=["Климат-контроль", "Камера заднего вида", "Подогрев сидений", "Панорама"],
    )
    summary = reference.model_copy(update={"extra": {}, "equipment": []})
    provider = Mock(
        name="auto_ru",
        search=AsyncMock(return_value=[summary]),
        get_listing_by_url=AsyncMock(return_value=reference),
    )
    monkeypatch.setattr("app.infra.listings.AutoRuProvider", Mock(return_value=provider))
    monkeypatch.setattr(
        "app.infra.listings.DromProvider", lambda: Mock(search=AsyncMock(return_value=[])),
    )
    enriched = await DirectListingProcessor()._supplement_equipment(car())
    assert len(proposal_features(enriched)) >= 4
    provider.get_listing_by_url.assert_awaited_once_with(reference.source_url)


@pytest.mark.asyncio
async def test_sparse_direct_quote_without_matching_trim_is_blocked() -> None:
    """Не выпускает КП с пустым оснащением, если нельзя установить точную версию."""
    with pytest.raises(QuoteError, match="Добавьте минимум четыре"):
        await DirectListingProcessor()._supplement_equipment(car(extra={}))


@pytest.mark.asyncio
async def test_checked_equipment_is_reused_after_worker_restart(tmp_path: Path) -> None:
    """Использует постоянный запасной список до новых сетевых запросов."""
    cache = FileCache(tmp_path)
    reference = car(
        source="auto_ru",
        external_id="99999999",
        source_url="https://auto.ru/cars/used/sale/volkswagen/teramont/99999999-abcdef12/",
        equipment=["Климат-контроль", "Камера заднего вида", "Подогрев сидений", "Панорама"],
    )
    await save_equipment_reference(cache, reference)
    enriched = await DirectListingProcessor(
        reference_cache=FileCache(tmp_path)
    )._supplement_equipment(car())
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
        LeasingCandidate(listing, VatStatus.UNKNOWN, Decimal(0)),
        Decimal(8_052_000),
        [photo.getvalue()],
    )
    text = " ".join(page.extract_text() for page in PdfReader(BytesIO(pdf)).pages)
    assert "Оснащение аналогичной версии" in text


async def test_slow_auto_ru_keeps_ready_drom_equipment(monkeypatch: pytest.MonkeyPatch) -> None:
    """При исчерпании общего срока берёт уже подтверждённое оснащение Дрома."""
    reference = car(
        external_id="87654321",
        source_url="https://auto.drom.ru/volkswagen/teramont/87654321.html",
        equipment=["Климат-контроль", "Камера заднего вида", "Подогрев сидений", "Панорама"],
    )

    async def stalled(filters: object) -> None:
        """Имитирует зависшую первую площадку."""
        await asyncio.Event().wait()

    monkeypatch.setattr("app.infra.listings.REFERENCE_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr("app.infra.listings.AutoRuProvider", lambda: Mock(search=stalled))
    monkeypatch.setattr(
        "app.infra.listings.DromProvider", lambda: Mock(search=AsyncMock(return_value=[reference])),
    )
    enriched = await DirectListingProcessor()._supplement_equipment(car())
    assert enriched.extra["borrowed_equipment_source"] == reference.source_url
