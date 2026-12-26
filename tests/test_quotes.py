import asyncio
import socket
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from app.api.dependencies import current_user
from app.api.main import app
from app.api.schemas.quotes import CreateQuote
from app.documents.offer import proposal_features
from app.domain.quote_contacts import QuoteContacts
from app.domain.schemas import CarListing
from app.infra.files import LocalFiles
from app.infra.listings import DirectListingProcessor, PinnedTransport, resolve_link
from app.providers.base import ProviderAccessRestricted, ProviderRequestRejected
from app.providers.playwright_pages import AutoRuPage
from app.quotes.models import (
    PreparedQuote,
    Quote,
    QuoteBranding,
    QuoteError,
    QuoteStage,
    Status,
    VehicleInfo,
)
from app.quotes.ports import Files
from app.quotes.service import QuoteService
from app.quotes.user_ports import UserQuotes
from app.services.leasing_selection import VatStatus
from pydantic import ValidationError
from test_auto_ru import DETAIL_HTML, URL


class MemoryQuotes:
    def __init__(self):
        self.item = None
        self.outbox = []

    async def create(
        self,
        url,
        platform,
        user_id=None,
        *,
        manual_price_rub=None,
        equipment=None,
        branding=QuoteBranding.AST,
        include_company_details: bool = False,
        enforce_daily_limit=False,
        contacts=None,
    ):
        now = datetime.now(UTC)
        self.item = Quote(
            uuid4(),
            url,
            platform,
            Status.QUEUED,
            1,
            now,
            now,
            manual_price_rub=manual_price_rub,
            equipment=equipment,
            branding=branding,
            include_company_details=include_company_details,
            contacts=contacts,
        )
        self.outbox.append(1)
        return self.item

    async def owned_by(self, quote_id, user_id):
        return bool(self.item and self.item.id == quote_id)

    async def get(self, quote_id):
        return self.item if self.item and self.item.id == quote_id else None

    async def retry(self, quote_id, *, quota_user_id=None):
        if self.item and self.item.id == quote_id and self.item.status == Status.FAILED:
            self.item = replace(
                self.item,
                status=Status.QUEUED,
                attempt=self.item.attempt + 1,
                error=None,
                processing_stage=None,
                processing_started_at=None,
                search_finished_at=None,
                processing_finished_at=None,
            )
            self.outbox.append(self.item.attempt)
            return self.item

    async def begin(self, quote_id, attempt):
        q = await self.get(quote_id)
        if q and q.attempt == attempt and q.status in (Status.QUEUED, Status.PROCESSING):
            self.item = replace(
                q,
                status=Status.PROCESSING,
                processing_stage=QuoteStage.LOADING_LISTING,
                processing_started_at=q.processing_started_at or datetime.now(UTC),
            )
            return self.item

    async def set_stage(
        self,
        quote_id,
        attempt,
        stage,
    ):
        q = await self.get(quote_id)
        if q and q.attempt == attempt and q.status == Status.PROCESSING:
            self.item = replace(
                q,
                processing_stage=stage,
                search_finished_at=(
                    datetime.now(UTC)
                    if stage == QuoteStage.PREPARING_PHOTOS
                    else q.search_finished_at
                ),
            )

    async def complete(
        self,
        quote_id,
        attempt,
        key,
        vehicle=None,
    ):
        self.item = replace(
            self.item,
            status=Status.READY,
            result_key=key,
            processing_finished_at=datetime.now(UTC),
            vehicle_make=vehicle.make if vehicle else None,
            vehicle_model=vehicle.model if vehicle else None,
            vehicle_year=vehicle.year if vehicle else None,
        )

    async def fail(
        self,
        quote_id,
        attempt,
        message,
        retry,
    ):
        self.item = replace(
            self.item,
            status=Status.QUEUED if retry else Status.FAILED,
            attempt=attempt + int(retry),
            error=message,
            processing_stage=None if retry else self.item.processing_stage,
            processing_started_at=None if retry else self.item.processing_started_at,
            search_finished_at=None if retry else self.item.search_finished_at or datetime.now(UTC),
            processing_finished_at=None if retry else datetime.now(UTC),
        )
        if retry:
            self.outbox.append(self.item.attempt)


class Processor:
    def __init__(self):
        self.calls = 0
        self.error = None
        self.prices = []
        self.equipment = []
        self.branding = []
        self.company_details: list[bool] = []
        self.contacts = []

    async def prepare(
        self,
        url,
        platform,
        *,
        manual_price_rub=None,
        equipment=None,
        branding=QuoteBranding.AST,
        include_company_details: bool = False,
        report_stage=None,
        contacts=None,
    ):
        self.calls += 1
        self.prices.append(manual_price_rub)
        self.equipment.append(equipment)
        self.branding.append(branding)
        self.company_details.append(include_company_details)
        self.contacts.append(contacts)
        if self.error:
            raise self.error
        await report_stage(QuoteStage.ANALYZING_LISTING)
        await report_stage(QuoteStage.PREPARING_PHOTOS)
        await report_stage(QuoteStage.CREATING_PDF)
        return PreparedQuote(b"%PDF-test", VehicleInfo("Toyota", "Camry", 2021))


@pytest.mark.asyncio
@pytest.mark.parametrize("branding", ["ast", "anonymous"])
@pytest.mark.parametrize("manual_price", [None, "1250000.57"])
async def test_create_process_download_and_duplicate(
    tmp_path,
    manual_price,
    branding,
    dishka_overrides,
):
    repo, processor, files = MemoryQuotes(), Processor(), LocalFiles(str(tmp_path))
    dishka_overrides({UserQuotes: repo, Files: files})
    service = QuoteService(repo, processor, files)

    async def authenticated():
        return {"id": uuid4(), "email": "test@example.com", "roles": [], "permissions": []}

    app.dependency_overrides[current_user] = authenticated
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            payload = {
                "branding": branding,
                "url": "https://auto.drom.ru/toyota/camry/12345678.html",
                "equipment": [" Камера ", "Подогрев сидений"],
            }
            if branding == "ast":
                payload["include_company_details"] = True
            else:
                invalid = {**payload, "include_company_details": True}
                assert (await client.post("/api/quotes", json=invalid)).status_code == 422
                assert repo.outbox == []
            if manual_price:
                payload["contacts"] = {
                    "manager_name": " Дмитрий ",
                    "manager_phone": " +7 900 000-00-00 ",
                    "manager_email": "manager@example.com",
                }
            if manual_price is not None:
                payload["manual_price_rub"] = manual_price
            obsolete = {**payload, "contacts": {"company_email": "office@example.com"}}
            assert (await client.post("/api/quotes", json=obsolete)).status_code == 422
            response = await client.post("/api/quotes", json=payload)
            assert response.status_code == 202
            assert response.json()["manual_price_rub"] == manual_price
            assert response.json()["branding"] == branding
            assert response.json()["include_company_details"] is (branding == "ast")
            assert "contacts" not in response.json()
            assert response.json()["processing_started_at"] is None
            quote = repo.item
            assert (await client.get(f"/api/quotes/{quote.id}")).json()["status"] == "queued"
            await service.process(quote.id, 1)
            await service.process(quote.id, 1)
            assert processor.equipment == [["Камера", "Подогрев сидений"]]
            assert processor.branding == [branding]
            assert processor.company_details == [branding == "ast"]
            assert processor.contacts == [
                QuoteContacts(
                    manager_name="Дмитрий",
                    manager_phone="+7 900 000-00-00",
                    manager_email="manager@example.com",
                )
                if manual_price
                else None,
            ]
            assert processor.calls == 1
            assert processor.prices == [Decimal(manual_price) if manual_price is not None else None]
            data = (await client.get(f"/api/quotes/{quote.id}")).json()
            assert data["processing_stage"] == QuoteStage.SAVING_PDF
            assert (
                data["processing_started_at"]
                <= data["search_finished_at"]
                <= data["processing_finished_at"]
            )
            assert (data["vehicle_make"], data["vehicle_model"], data["vehicle_year"]) == (
                "Toyota",
                "Camry",
                2021,
            )
            pdf = await client.get(f"/api/quotes/{quote.id}/pdf")
            assert pdf.status_code == 200 and pdf.content == b"%PDF-test"
    finally:
        app.dependency_overrides.pop(current_user, None)


@pytest.mark.asyncio
async def test_failed_retry_and_temporary_limit(tmp_path):
    repo, processor = MemoryQuotes(), Processor()
    service = QuoteService(repo, processor, LocalFiles(str(tmp_path)), max_attempts=2)
    price = Decimal("1250000.57")
    quote = await repo.create(
        "url", "drom", manual_price_rub=price, branding=QuoteBranding.ANONYMOUS
    )
    processor.error = QuoteError("Площадка временно недоступна", temporary=True)
    await service.process(quote.id, 1)
    assert repo.item.status == Status.QUEUED and repo.outbox == [1, 2]
    assert repo.item.processing_started_at is None
    await service.process(quote.id, 2)
    assert repo.item.status == Status.FAILED and repo.item.error
    assert repo.item.processing_stage == QuoteStage.LOADING_LISTING
    assert repo.item.processing_started_at <= repo.item.search_finished_at
    assert repo.item.search_finished_at <= repo.item.processing_finished_at
    processor.error = None
    await repo.retry(quote.id)
    assert repo.item.processing_started_at is None
    assert repo.item.search_finished_at is None
    assert repo.item.processing_finished_at is None
    await service.process(quote.id, 3)
    assert repo.item.status == Status.READY
    assert processor.prices == [price, price, price]
    assert processor.branding == [QuoteBranding.ANONYMOUS] * 3


@pytest.mark.parametrize("price", ["0", "-1", "0.001", "10000000000", "NaN", "Infinity", True])
def test_invalid_manual_price_is_rejected(price):
    with pytest.raises(ValidationError, match="manual_price_rub"):
        CreateQuote(url="https://auto.drom.ru/toyota/camry/12345678.html", manual_price_rub=price)


@pytest.mark.parametrize(
    "url",
    [
        "http://auto.ru/",
        "https://localhost/",
        "https://auto.ru@127.0.0.1/",
        "https://auto.ru/cars/",
        "https://auto.drom.ru/search/",
    ],
)
def test_unsupported_links(url):
    with pytest.raises(ValueError):
        resolve_link(url)


@pytest.mark.parametrize(
    ("url", "marketplace"),
    [
        ("https://auto.ru/cars/", "Auto.ru"),
        ("https://auto.drom.ru/search/", "Дром"),
        ("https://drom.ru/", "Дром"),
    ],
)
def test_non_listing_links_explain_how_to_get_the_right_url(url, marketplace):
    with pytest.raises(ValueError, match=rf"объявление конкретного автомобиля.*{marketplace}"):
        resolve_link(url)


def test_link_normalization():
    assert resolve_link("https://auto.drom.ru/toyota/camry/12345678.html?utm_source=x")[0] == "drom"
    assert resolve_link("https://auto.ru/cars/used/sale/bmw/x5/123456789-abcdef/")[0] == "auto_ru"
    url = "https://auto.ru/cars/new/group/lexus/gx/23625859/24007595/1133967224-c2e44cbb/"
    assert resolve_link(url + "?itemFrom=card-group") == ("auto_ru", url)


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
    service = QuoteService(repo, DirectListingProcessor(), LocalFiles(str(tmp_path)))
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
        await DirectListingProcessor().prepare(
            "https://auto.drom.ru/toyota/camry/12345678.html", "drom"
        )
    assert not error.value.temporary

    class MissingProvider(DeniedProvider):
        async def get_listing_by_url(self, url):
            raise ProviderRequestRejected("secret details", status_code=404)

    monkeypatch.setattr("app.infra.listings.DromProvider", MissingProvider)
    with pytest.raises(QuoteError, match="удалено"):
        await DirectListingProcessor().prepare(
            "https://auto.drom.ru/toyota/camry/12345678.html", "drom"
        )


@pytest.mark.parametrize("photos", [[], [None, b"interior"]])
async def test_direct_quote_reports_missing_cover_before_rendering(
    monkeypatch: pytest.MonkeyPatch,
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
    provider = Mock(get_listing_by_url=AsyncMock(return_value=listing))
    render = Mock()
    monkeypatch.setattr("app.infra.listings.DromProvider", Mock(return_value=provider))
    monkeypatch.setattr("app.infra.listings.leasing_client", Mock())
    monkeypatch.setattr("app.infra.listings.photo_client", Mock())
    monkeypatch.setattr(
        "app.infra.listings.analyze_listing", AsyncMock(return_value=(listing, None))
    )
    monkeypatch.setattr(
        "app.infra.listings.prepare_reviewed_photos", AsyncMock(return_value=photos)
    )
    monkeypatch.setattr("app.infra.listings.render_offer", render)
    with pytest.raises(QuoteError, match="основное фото") as error:
        await DirectListingProcessor().prepare(
            "https://auto.drom.ru/toyota/camry/12345678.html",
            "drom",
        )
    assert not error.value.temporary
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

    async def report_stage(stage):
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
    monkeypatch.setattr("app.infra.listings.leasing_client", lambda settings: None)
    monkeypatch.setattr("app.infra.listings.photo_client", lambda settings: None)
    monkeypatch.setenv("LEASING_VAT_RATE", "0.22")
    monkeypatch.setenv("LEASING_MARKUP_RATE", "0")
    monkeypatch.setenv("LEASING_MARKUP_MIN_RUB", "0")
    monkeypatch.setattr(
        DirectListingProcessor,
        "_supplement_equipment",
        AsyncMock(side_effect=lambda car: car),
    )
    assert (
        await DirectListingProcessor().prepare(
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
async def test_pinned_transport_rejects_private_dns(monkeypatch):
    async def lookup(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    transport = PinnedTransport()
    try:
        with pytest.raises(httpx.RequestError):
            await transport.handle_async_request(httpx.Request("GET", "https://auto.ru/cars/"))
    finally:
        await transport.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("html", "message"),
    [
        (
            '<h1 class="CardHead__title">Volkswagen Teramont Pro II, 2026</h1>'
            '<div class="CardSold-uNgNP"><div class="CardSold__title-ThR29">'
            "Этот автомобиль уже продан</div></div>",
            "Автомобиль уже продан. Для КП выберите другое объявление.",
        ),
        (
            DETAIL_HTML + '<div class="CardSold__title-x">Этот автомобиль уже продан</div>',
            "Автомобиль уже продан. Для КП выберите другое объявление.",
        ),
        (
            '<div hidden><div class="CardSold__title-x">Этот автомобиль уже продан</div></div>'
            '<div class="CardDescriptionHTML-x">Этот автомобиль уже продан</div>',
            "Не удалось прочитать данные автомобиля на Авто.ру. "
            "Проверьте ссылку и доступность объявления.",
        ),
    ],
    ids=["sold", "sold-with-old-price", "unreadable"],
)
async def test_auto_ru_failure_in_quote_history(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    html: str,
    message: str,
) -> None:
    """Сохраняет причину отказа в заявке без автоматического повтора и создания PDF."""
    lookup = AsyncMock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))])
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    page = AutoRuPage(html=html, catalog_specs={})
    monkeypatch.setattr("app.infra.listings.VisibleAutoRuLoader.load", AsyncMock(return_value=page))
    repo = MemoryQuotes()
    quote = await repo.create(URL, "auto_ru", include_company_details=True)
    service = QuoteService(repo, DirectListingProcessor(), LocalFiles(str(tmp_path)))
    await service.process(quote.id, 1)
    result = await repo.get(quote.id)
    assert result.status == Status.FAILED
    assert result.error == message
    assert result.result_key is None
    assert repo.outbox == [1]


@pytest.mark.asyncio
async def test_direct_auto_ru_quote_includes_catalog_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Передаёт опции из панели Auto.ru в оснащение сформированного КП."""

    async def lookup(*args: object, **kwargs: object) -> list[tuple]:
        """Возвращает публичный адрес для изолированной проверки."""
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]

    class Browser:
        """Возвращает страницу с опциями каталога без обращения к сети."""

        def __init__(self, *, pinned_ip: str) -> None:
            """Проверяет закреплённый адрес браузера."""
            assert pinned_ip == "8.8.8.8"

        async def load(self, url: str) -> AutoRuPage:
            """Возвращает HTML и список из панели комплектации."""
            assert url == URL
            return AutoRuPage(
                html=DETAIL_HTML,
                catalog_specs={},
                catalog_equipment=[
                    "Подогрев сидений",
                    "Климат-контроль",
                    "Камера заднего вида",
                    "Легкосплавные диски",
                ],
            )

    async def analyze(car, client, cache=None):
        """Сохраняет разобранные данные объявления."""
        return car, None

    async def photos(*args, **kwargs):
        """Исключает загрузку фотографий в проверке."""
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
        """Проверяет опцию в данных, используемых шаблоном КП."""
        assert not include_company_details
        assert "Подогрев сидений (по каталогу)" in proposal_features(candidate.listing)
        return b"pdf"

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    monkeypatch.setattr("app.infra.listings.VisibleAutoRuLoader", Browser)
    monkeypatch.setattr("app.infra.listings.analyze_listing", analyze)
    monkeypatch.setattr("app.infra.listings.prepare_reviewed_photos", photos)
    monkeypatch.setattr("app.infra.listings.render_offer", render)
    monkeypatch.setattr("app.infra.listings.leasing_client", lambda settings: None)
    monkeypatch.setattr("app.infra.listings.photo_client", lambda settings: None)
    result = await DirectListingProcessor().prepare(URL, "auto_ru")
    assert result.content == b"pdf"


@pytest.mark.asyncio
async def test_auto_ru_browser_rejects_private_dns(monkeypatch):
    async def lookup(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    with pytest.raises(QuoteError, match="Не удалось получить объявление"):
        await DirectListingProcessor().prepare(
            "https://auto.ru/cars/used/sale/bmw/x5/123456789-abcdef/", "auto_ru"
        )


@pytest.mark.asyncio
async def test_auto_ru_browser_reports_captcha(monkeypatch):
    async def lookup(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]

    class Browser:
        def __init__(self, *, pinned_ip):
            assert pinned_ip == "8.8.8.8"

        async def load(self, url):
            raise ProviderAccessRestricted("CAPTCHA")

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    monkeypatch.setattr("app.infra.listings.VisibleAutoRuLoader", Browser)
    with pytest.raises(QuoteError, match="CAPTCHA") as error:
        await DirectListingProcessor().prepare(
            "https://auto.ru/cars/used/sale/bmw/x5/123456789-abcdef/", "auto_ru"
        )
    assert not error.value.temporary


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
    monkeypatch.setattr("app.infra.listings.leasing_client", lambda settings: None)
    monkeypatch.setattr("app.infra.listings.photo_client", lambda settings: None)
    monkeypatch.setenv("LEASING_VAT_RATE", "0.22")
    monkeypatch.setenv("LEASING_MARKUP_RATE", "0")
    monkeypatch.setenv("LEASING_MARKUP_MIN_RUB", "100000")
    assert (
        await DirectListingProcessor().prepare(
            "https://auto.drom.ru/novosibirsk/mitsubishi/l200/610298140.html",
            "drom",
            manual_price_rub=manual_price,
        )
    ).content == b"pdf"
    assert captured == {"vat": VatStatus(expected_vat), "price": Decimal(expected_price)}
