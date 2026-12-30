from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from app.api.dependencies import current_user
from app.api.main import app
from app.api.schemas.quotes import CreateQuote
from app.domain.quote_contacts import QuoteContacts
from app.infra.files import LocalFiles
from app.infra.listings import resolve_link
from app.quotes.models import (
    PreparedQuote,
    QuoteBranding,
    QuoteError,
    QuoteStage,
    Status,
    VehicleInfo,
)
from app.quotes.ports import Files
from app.quotes.service import QuoteService
from app.quotes.user_ports import UserQuotes
from pydantic import ValidationError
from support.quotes import MemoryQuotes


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
