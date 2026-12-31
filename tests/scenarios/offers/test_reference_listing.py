from decimal import Decimal
from unittest.mock import AsyncMock, Mock

import pytest
from app.core.config import Settings
from app.domain.offer_calculation import VatStatus
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.seller_type import SellerType
from app.offers.contracts import PreparedOffer
from app.offers.diagnostics.report import OfferDiagnostics
from app.offers.ports import OfferAdapters
from app.providers.base import ProviderUnavailable
from app.services.offer_workflow import prepare_offer
from support.offers import FIXED_MARKUP

pytestmark = pytest.mark.usefixtures("offline_engine_catalog")


@pytest.mark.parametrize(
    ("included", "address", "other_price"),
    [
        (True, "Москва", 4_550_000),
        (True, "Москва", 4_000_000),
        (False, "Москва", 4_550_000),
        (True, "Республика Дагестан, Махачкала, ул. Максима Горького, 20", 4_550_000),
        (True, "Респ. Дагестан, с. Гуниб", 4_550_000),
        (True, "", 4_550_000),
        (True, None, 4_550_000),
    ],
)
async def test_bmw_x1_compares_reference_with_other_listings(
    adapters: OfferAdapters,
    monkeypatch: pytest.MonkeyPatch,
    included: bool,
    address: str | None,
    other_price: int,
) -> None:
    """Пример из письма участвует в общем сравнении с учётом НДС, бюджета и адреса."""
    url = "https://www.avito.ru/moskva/avtomobili/bmw_x1_2.0_amt_2024_55_184_km_8533912964"
    text = f"BMW X1 до 5.8 млн с НДС ({url}?utm_campaign=native)"
    filters = CarSearchFilters(
        brand="BMW",
        model="X1",
        year_from=2024,
        year_to=2024,
        budget_rub=5_800_000,
        vat_required=True,
        vehicle_condition="used",
        max_mileage_km=55_184,
        search_request=text,
    )
    reference = CarListing(
        source="avtonika",
        external_id="internal",
        source_url=url,
        city="Москва",
        brand="BMW",
        model="X1",
        year=2024,
        mileage_km=55_184,
        price=5_578_000,
        currency="RUB",
        country="RU",
        photos=["https://example.com/photo.jpg"],
        equipment=[],
    )
    other = reference.model_copy(
        update={
            "external_id": "other",
            "source_url": url.replace("8533912964", "8533912965"),
            "price": Decimal(other_price),
            "equipment": ["Подогрев сидений"],
        },
    )
    provider = AsyncMock()
    provider.search.return_value = [other, reference]
    detail = reference.model_copy(
        update={"description_original": "Цена с НДС" if included else ""},
    )
    provider.get_listing.side_effect = {"internal": detail, "other": other}.__getitem__

    async def read_avito(link: str) -> CarListing:
        """Возвращает расположение с оригинальной площадки независимо от данных агрегатора."""
        actual = address if link == url else "Самара"
        if actual is None:
            raise ProviderUnavailable("Нет доступа к карточке")
        return reference.model_copy(
            update={
                "source": "avito",
                "source_url": link,
                "external_id": link.rsplit("_", 1)[1],
                "equipment": ["Кожаный руль", "Камера заднего вида"],
                "extra": {
                    "avito_listing_address": actual,
                    "seller_type": "business" if link == url else "individual",
                },
            },
        )

    monkeypatch.setattr(
        "app.offers.scenarios.extract_requests.ExtractVehicleRequests.filters",
        AsyncMock(return_value=filters),
    )
    adapters.analyze = AsyncMock(side_effect=lambda car, client: (car, VatStatus.UNKNOWN))
    adapters.review = AsyncMock(return_value=[b"photo"])
    render = Mock(return_value=b"pdf")
    adapters.render = render
    diagnostics = OfferDiagnostics()
    offer = await prepare_offer(
        text,
        Settings(enabled_providers="avtonika"),
        Decimal("0.22"),
        FIXED_MARKUP,
        provider_factory=lambda name: provider,
        read_avito=read_avito,
        diagnostics=diagnostics,
        adapters=adapters,
    )
    reference_allowed = included and address == "Москва" and other_price == 4_550_000
    assert offer == PreparedOffer(b"pdf", url if reference_allowed else other.source_url)
    assert render.call_args
    equipment = render.call_args.args[0].listing.equipment
    assert "Камера заднего вида" in equipment
    assert ("Подогрев сидений" in equipment) is not reference_allowed
    rows = diagnostics.comparison("BMW X1", offer.listing_url)
    assert {row["url"] for row in rows} == {url, other.source_url}
    assert [row["url"] for row in rows if row["selected"]] == [offer.listing_url]
    assert all(row["offer_rub"] and not row["reason"] for row in rows if row["selected"])
    assert offer.calculation is not None
    assert offer.calculation.total_rub == offer.price_rub
    assert offer.calculation.listing_price_rub == offer.listing_price_rub
    assert offer.calculation.markup_rub == 200_000
    assert offer.calculation.vat_status == (
        VatStatus.INCLUDED if reference_allowed else VatStatus.UNKNOWN
    )
    assert offer.seller_type == (
        SellerType.BUSINESS if reference_allowed else SellerType.INDIVIDUAL
    )
    assert offer.listing_city == ("Москва" if reference_allowed else "Самара")
