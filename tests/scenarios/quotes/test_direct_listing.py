import asyncio
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from app.domain.offer_calculation import VatStatus
from app.domain.schemas import CarListing
from app.infra.files import LocalFiles
from app.infra.listings import build_direct_quote
from app.providers.base import ProviderAccessRestricted, ProviderRequestRejected
from app.quotes.models import (
    QuoteError,
    QuoteStage,
    Status,
)
from app.quotes.service import QuoteService
from support.quotes import MemoryQuotes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("banner", "reason"),
    [
        (
            '<div data-ftid="prevent_sold_archived-title">Автомобиль снят с продажи</div>',
            "Автомобиль снят с продажи",
        ),
        (
            '<div data-ftid="prevent_sold-title">Автомобиль снят с продажи</div>',
            "Автомобиль снят с продажи",
        ),
        (
            '<div data-ftid="prevent_sold-title">Автомобиль уже продан</div>',
            "Автомобиль уже продан",
        ),
    ],
)
async def test_closed_drom_quote_reports_status_without_retry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    banner: str,
    reason: str,
) -> None:
    """Отклоняет закрытую карточку даже со старой ценой и ценой менеджера."""
    url = "https://auto.drom.ru/vladivostok/audi/q2/243401159.html"
    html = (
        '<script type="application/ld+json">{"@type":"Offer",'
        f'"url":"{url}","price":2550000,"priceCurrency":"RUB"'
        "}</script>" + banner
    )
    response = httpx.Response(200, text=html, headers={"content-type": "text/html"})
    transport = httpx.MockTransport(lambda request: response)
    monkeypatch.setattr("app.infra.listings.PinnedTransport", lambda: transport)
    repo = MemoryQuotes()
    quote = await repo.create(url, "drom", manual_price_rub=Decimal("2600000"))
    service = QuoteService(repo, build_direct_quote(), LocalFiles(str(tmp_path)))
    await service.process(quote.id, 1)
    result = await repo.get(quote.id)
    assert result.status == Status.FAILED
    assert result.error == f"{reason}. Для КП выберите другое объявление."
    assert result.result_key is None
    assert repo.outbox == [1]


@pytest.mark.asyncio
async def test_provider_restricted_and_unavailable(monkeypatch):
    class DeniedProvider:
        def __init__(self, **kwargs):
            pass

        async def get_listing_by_url(self, url):
            raise ProviderAccessRestricted("secret details")

    monkeypatch.setattr("app.infra.listings.DromProvider", DeniedProvider)
    with pytest.raises(QuoteError, match="CAPTCHA") as error:
        await build_direct_quote().prepare(
            "https://auto.drom.ru/toyota/camry/12345678.html", "drom"
        )
    assert not error.value.temporary

    class MissingProvider(DeniedProvider):
        async def get_listing_by_url(self, url):
            raise ProviderRequestRejected("secret details", status_code=404)

    monkeypatch.setattr("app.infra.listings.DromProvider", MissingProvider)
    with pytest.raises(QuoteError, match="удалено"):
        await build_direct_quote().prepare(
            "https://auto.drom.ru/toyota/camry/12345678.html", "drom"
        )


@pytest.mark.parametrize("photos", [[], [None, b"interior"]])
async def test_direct_quote_reports_missing_cover_before_rendering(
    photos: list[bytes | None],
) -> None:
    """Возвращает понятный отказ, если галерея пуста или для обложки нет подходящего фото."""
    listing = CarListing(
        source="drom",
        external_id="12345678",
        brand="Toyota",
        model="Camry",
        price=Decimal(1_000_000),
        currency="RUB",
        country="RU",
    )
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def supplement(car: CarListing) -> CarListing:
        """Имитирует незавершённый запрос каталога при проверке обложки."""
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
        return car

    async def review(car: CarListing) -> list[bytes | None]:
        """Возвращает отказ только после начала запроса каталога."""
        await asyncio.wait_for(started.wait(), timeout=1)
        return photos

    render = Mock()
    processor = build_direct_quote()
    processor.load = AsyncMock(return_value=listing)
    processor.analyze = AsyncMock(return_value=listing)
    processor.review = review
    processor.supplement = supplement
    processor.render = render
    with pytest.raises(QuoteError, match="основное фото") as error:
        await processor.prepare(
            "https://auto.drom.ru/toyota/camry/12345678.html",
            "drom",
        )
    assert not error.value.temporary
    assert cancelled.is_set()
    render.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("analysis_fails", [False, True])
async def test_direct_quote_uses_codex_analysis_with_conservative_fallback(
    monkeypatch,
    analysis_fails,
):
    listing = CarListing(
        source="drom",
        external_id="12345678",
        brand="BMW",
        model="X5",
        price=1000000,
        currency="RUB",
        country="RU",
        description_original="" if analysis_fails else "Цена с НДС.",
    )
    captured = {}
    stages = []

    async def report_stage(
        stage: QuoteStage,
        vehicle: object = None,
        photo_seconds: int | None = None,
    ) -> None:
        """Фиксирует порядок этапов обработки."""
        stages.append(stage)

    class Provider:
        def __init__(self, **kwargs):
            pass

        async def get_listing_by_url(self, url):
            return listing

    async def analyze(car, client, cache=None):
        assert stages == [QuoteStage.ANALYZING_LISTING]
        if analysis_fails:
            raise TimeoutError("temporary")
        return car.model_copy(update={"equipment": ["Панорамная крыша"]}), VatStatus.INCLUDED

    async def normalize(items, client):
        assert items[0] == "Камера"
        return ["Камера кругового обзора", *items[1:]]

    async def photos(*args, **kwargs):
        assert stages[-1] == QuoteStage.PREPARING_PHOTOS
        return [b"cover"]

    def render(
        candidate,
        price,
        images,
        *,
        fixed_price,
        branding,
        include_company_details: bool,
        contacts,
    ):
        assert include_company_details
        assert stages[-1] == QuoteStage.CREATING_PDF
        assert not fixed_price
        captured.update(vat=candidate.vat, equipment=candidate.listing.equipment, price=price)
        return b"pdf"

    monkeypatch.setattr("app.infra.listings.DromProvider", Provider)
    monkeypatch.setattr("app.infra.listings.analyze_listing", analyze)
    monkeypatch.setattr("app.infra.listings.normalize_equipment", normalize)
    monkeypatch.setattr("app.infra.listings.prepare_reviewed_photos", photos)
    monkeypatch.setattr("app.infra.listings.render_offer", render)
    monkeypatch.setattr("app.infra.listings.offer_client", lambda settings: None)
    monkeypatch.setattr("app.infra.listings.photo_client", lambda settings: None)
    monkeypatch.setenv("OFFER_VAT_RATE", "0.22")
    monkeypatch.setenv("OFFER_MARKUP_RATE", "0")
    monkeypatch.setenv("OFFER_MARKUP_MIN_RUB", "0")
    processor = build_direct_quote()
    processor.supplement = AsyncMock(side_effect=lambda car: car)
    assert (
        await processor.prepare(
            "https://auto.drom.ru/toyota/camry/12345678.html",
            "drom",
            equipment=["Камера"],
            include_company_details=True,
            report_stage=report_stage,
        )
    ).content == b"pdf"
    assert captured["vat"] == (VatStatus.UNKNOWN if analysis_fails else VatStatus.INCLUDED)
    assert captured["price"] == (Decimal(1220000) if analysis_fails else Decimal(1000000))
    assert captured["equipment"] == (
        ["Камера кругового обзора"]
        if analysis_fails
        else ["Камера кругового обзора", "Панорамная крыша"]
    )
    assert stages == [
        QuoteStage.ANALYZING_LISTING,
        QuoteStage.PREPARING_PHOTOS,
        QuoteStage.CREATING_PDF,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("description", "manual_price", "expected_vat", "expected_price"),
    [
        (
            "Новый автомобиль, ЦЕНА УКАЗАНА С ПОЛНЫМ НДС, автомобиль для европейского рынка.",
            None,
            "included",
            "5900000.00",
        ),
        ("Цена без НДС.", None, "excluded", "7198000.00"),
        ("Возможна цена с полным НДС.", None, "unknown", "7198000.00"),
        ("Цена без НДС.", Decimal("6212345.57"), "excluded", "6212345.57"),
    ],
)
async def test_direct_quote_recovers_vat_from_source_if_analysis_unavailable(
    monkeypatch,
    description,
    manual_price,
    expected_vat,
    expected_price,
):
    listing = CarListing(
        source="drom",
        external_id="610298140",
        brand="Mitsubishi",
        model="L200",
        price=5_800_000,
        currency="RUB",
        country="RU",
        description_original=description,
        equipment=[
            "Климат-контроль",
            "Камера заднего вида",
            "Подогрев сидений",
            "Легкосплавные диски",
        ],
    )
    captured = {}

    class Provider:
        def __init__(self, **kwargs):
            pass

        async def get_listing_by_url(self, url):
            return listing

    async def unavailable(*args):
        raise TimeoutError("temporary")

    async def photos(*args, **kwargs):
        return [b"cover"]

    def render(
        candidate,
        price,
        images,
        *,
        fixed_price,
        branding,
        include_company_details: bool,
        contacts,
    ):
        assert not include_company_details
        assert fixed_price == (manual_price is not None)
        captured.update(vat=candidate.vat, price=price)
        return b"pdf"

    monkeypatch.setattr("app.infra.listings.DromProvider", Provider)
    monkeypatch.setattr("app.infra.listings.analyze_listing", unavailable)
    monkeypatch.setattr("app.infra.listings.prepare_reviewed_photos", photos)
    monkeypatch.setattr("app.infra.listings.render_offer", render)
    monkeypatch.setattr("app.infra.listings.offer_client", lambda settings: None)
    monkeypatch.setattr("app.infra.listings.photo_client", lambda settings: None)
    monkeypatch.setenv("OFFER_VAT_RATE", "0.22")
    monkeypatch.setenv("OFFER_MARKUP_RATE", "0")
    monkeypatch.setenv("OFFER_MARKUP_MIN_RUB", "100000")
    assert (
        await build_direct_quote().prepare(
            "https://auto.drom.ru/novosibirsk/mitsubishi/l200/610298140.html",
            "drom",
            manual_price_rub=manual_price,
        )
    ).content == b"pdf"
    assert captured == {"vat": VatStatus(expected_vat), "price": Decimal(expected_price)}
