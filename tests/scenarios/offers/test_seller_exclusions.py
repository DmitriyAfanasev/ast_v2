from decimal import Decimal
from uuid import uuid4

import pytest
from app.core.config import Settings
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.seller_exclusions import SellerExclusion, SellerMatchType, SellerRules
from app.offers.ports import OfferAdapters
from app.services.offer_diagnostics import OfferDiagnostics
from app.services.offer_workflow import prepare_offer
from support.offers import NO_MARKUP

pytestmark = pytest.mark.usefixtures("offline_engine_catalog")


@pytest.mark.parametrize(("known_in_search", "fetches"), [(True, []), (False, ["1"])])
@pytest.mark.parametrize("match_type", list(SellerMatchType))
async def test_offer_skips_excluded_seller(
    adapters: OfferAdapters,
    known_in_search: bool,
    fetches: list[str],
    match_type: SellerMatchType,
) -> None:
    """Исключает продавца по данным выдачи или карточки до анализа объявления."""
    listing = CarListing(
        source="auto_ru",
        external_id="1",
        brand="BMW",
        model="X3",
        price=4_000_000,
        currency="RUB",
        country="RU",
    )
    seller = "  ТЕСТ   Авто " if match_type == SellerMatchType.EXACT else "Тест Авто Сочи"
    detail = listing.model_copy(update={"extra": {"seller_organization": seller}})
    fetched: list[str] = []

    class Marketplace:
        """Возвращает одну карточку с поэтапным уточнением продавца."""

        async def search(self, filters: CarSearchFilters) -> list[CarListing]:
            """Возвращает выдачу с известным или неизвестным продавцом."""
            return [detail if known_in_search else listing]

        async def get_listing(self, external_id: str) -> CarListing:
            """Уточняет название организации на странице объявления."""
            fetched.append(external_id)
            return detail

    async def extract(request: str, client: object) -> CarSearchFilters:
        """Имитирует извлечение параметров BMW X3 из письма."""
        return CarSearchFilters(brand="BMW", model="X3")

    adapters.extract = extract
    adapters.provider = lambda _: Marketplace()
    diagnostics = OfferDiagnostics()
    result = await prepare_offer(
        "Заявка на BMW X3",
        Settings(enabled_providers="auto_ru"),
        Decimal(0),
        NO_MARKUP,
        excluded_sellers=SellerRules.from_entries(
            [SellerExclusion(uuid4(), "Тест Авто", match_type)],
        ),
        diagnostics=diagnostics,
        adapters=adapters,
    )
    assert result is None
    assert fetched == fetches
    assert "Организация продавца исключена из подбора." in diagnostics.summary()
    if match_type == SellerMatchType.WORD_PREFIX:
        assert "Совпало начало названия." in diagnostics.summary()
