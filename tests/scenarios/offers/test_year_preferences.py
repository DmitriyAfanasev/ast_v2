from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from app.core.config import Settings
from app.domain.offer_calculation import VatStatus
from app.domain.schemas import CarListing, CarSearchFilters
from app.offers.ports import OfferAdapters
from app.services.offer_workflow import prepare_offer
from app.services.photo_review import ReviewedPhotos
from support.offers import NO_MARKUP

pytestmark = pytest.mark.usefixtures("offline_engine_catalog")


@pytest.mark.parametrize(
    ("match", "attempts"),
    [
        ("initial", 1),
        ("month", 1),
        ("alternative", 5),
        ("photo", 5),
        ("previous", 7),
        ("over-budget", 7),
        ("closer", 7),
        ("none", 7),
    ],
)
async def test_offer_expands_search_before_changing_year(
    adapters: OfferAdapters,
    fortuner: CarListing,
    match: str,
    attempts: int,
) -> None:
    """Расширяет поиск до варианта в бюджете или выбирает минимальное превышение."""
    filters = CarSearchFilters(
        brand="Toyota",
        model="Fortuner",
        year_from=2026,
        year_to=2026,
        trim="Luxury",
        color="black",
        interior_colors=["white"],
        preferred_body_colors=["black"],
        budget_rub=15_000_000,
    )
    now = datetime.now(UTC)

    def car(key: str, **changes: object) -> CarListing:
        """Создаёт вариант одной модели с собственной ссылкой."""
        return fortuner.model_copy(
            update={"external_id": key, "source_url": f"https://example.com/{key}", **changes},
        )

    exact = car(
        "exact",
        color="black",
        extra={"attributes": {"Комплектация": "Luxury"}},
        price=Decimal(14_000_000),
        published_at=now - timedelta(days=5 if match == "initial" else 21),
    )
    offers = [
        car("wrong-model", model="Camry"),
        car("wrong-brand", brand="BMW"),
        car("old", published_at=now - timedelta(days=31)),
        car("high-mileage", mileage_km=10_001),
    ]
    expensive = car("over-budget", price=Decimal(16_000_000))
    if match != "none":
        offers.append(expensive)
    if match in {"initial", "month", "alternative", "photo"}:
        offers.append(fortuner)
    if match in {"initial", "month", "photo"}:
        offers.append(exact)
    extra = [car("black", color="black", price=Decimal(12_010_000))]
    earlier = [
        car("2025", year=2025, mileage_km=2_000, price=Decimal(9_500_000)),
        car("2024", year=2024, mileage_km=8_000, price=Decimal(9_000_000)),
        car("2023", year=2023, mileage_km=500, price=Decimal(8_000_000)),
    ]
    closer = car("closer", year=2025, price=Decimal(15_500_000))
    by_id = {item.external_id: item for item in [*offers, *extra, *earlier, closer]}

    async def search(query: CarSearchFilters) -> list[CarListing]:
        """Имитирует выпадение базовой версии из расширенной выдачи."""
        if query.year_from == 2024:
            if match == "closer":
                return [closer]
            return earlier if match == "previous" else []
        if query.trim is None:
            return extra if match == "alternative" else []
        return offers

    provider = AsyncMock()
    provider.search.side_effect = search
    provider.get_listing.side_effect = by_id.__getitem__
    adapters.extract = AsyncMock(return_value=filters)
    adapters.provider = lambda _: provider
    adapters.review = AsyncMock(
        return_value=ReviewedPhotos(
            [b"cover"],
            verified_body_color="black",
            verified_interior_color="beige" if match == "photo" else "white",
        ),
    )
    adapters.render = lambda *args: b"pdf"
    offer = await prepare_offer(
        "Чёрная Toyota Fortuner Luxury 2026 на белом",
        Settings(enabled_providers="auto_ru"),
        Decimal(0),
        NO_MARKUP,
        adapters=adapters,
    )
    expected = {
        "initial": exact,
        "month": exact,
        "previous": earlier[1],
        "over-budget": expensive,
        "closer": closer,
    }
    if match == "none":
        assert offer is None
    else:
        assert offer and offer.listing_url == expected.get(match, fortuner).source_url
    queries = [call.args[0] for call in provider.search.await_args_list]
    assert len(queries) == attempts
    if match == "alternative":
        assert not queries[-1].search_colors and not queries[-1].interior_colors
        assert not queries[-1].preferred_body_colors and not queries[-1].search_request
    if match == "previous":
        assert [(q.year_from, q.year_to, q.search_max_mileage_km) for q in queries[-2:]] == [
            (2024, 2025, 1_000),
            (2024, 2025, 10_000),
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("current_white", [False, True])
async def test_unspecified_year_prefers_cheaper_white_previous_year(
    adapters: OfferAdapters,
    current_white: bool,
) -> None:
    """Сохраняет приоритет текущего года, если белый вариант там найден."""
    year = datetime.now().year
    filters_seen: list[CarSearchFilters] = []
    cars = [
        CarListing(
            source="drom",
            external_id=key,
            source_url=f"https://example.com/{key}",
            brand="Li Auto",
            model="L7",
            year=car_year,
            price=price,
            currency="RUB",
            country="RU",
            color=color,
            mileage_km=0,
            equipment=["Климат-контроль"],
            photos=[f"https://example.com/{key}.jpg"],
        )
        for key, car_year, price, color in (
            ("blue", year, Decimal(10_390_000), "blue"),
            ("white", year - 1, Decimal(8_150_000), "white"),
            *([("current-white", year, Decimal(10_200_000), "white")] if current_white else []),
        )
    ]

    class Provider:
        """Отдаёт карточки двух лет с актуальными данными."""

        async def search(self, filters: CarSearchFilters) -> list[CarListing]:
            """Запоминает параметры и возвращает объявления в порядке площадки."""
            filters_seen.append(filters)
            return [
                car
                for car in cars
                if (filters.year_from is None or car.year >= filters.year_from)
                and (filters.year_to is None or car.year <= filters.year_to)
                and (not filters.search_colors or car.color in filters.search_colors)
            ]

        async def get_listing(self, listing_id: str) -> CarListing:
            """Подтверждает наличие карточки на момент подготовки КП."""
            return next(car for car in cars if car.external_id == listing_id)

    async def extract(text: str, client: object) -> CarSearchFilters:
        """Имитирует разбор короткого письма без года и цвета."""
        return CarSearchFilters(brand="Li Auto", model="L7")

    async def analyze(car: CarListing, client: object) -> tuple[CarListing, VatStatus]:
        """Сохраняет подтверждённые характеристики объявления."""
        return car, VatStatus.UNKNOWN

    adapters.extract = extract
    adapters.provider = lambda _: Provider()
    adapters.analyze = analyze
    adapters.review = AsyncMock(
        return_value=ReviewedPhotos([b"cover"], verified_body_color="white")
    )
    adapters.render = lambda *args: b"pdf"
    offer = await prepare_offer(
        "Ищу белый лисян 7",
        Settings(enabled_providers="drom"),
        Decimal(0),
        NO_MARKUP,
        adapters=adapters,
    )
    expected = "current-white" if current_white else "white"
    assert offer is not None and offer.listing_url == f"https://example.com/{expected}"
    assert filters_seen[0].year_from == year
    assert (
        any(query.year_from == year - 1 and query.year_to == year - 1 for query in filters_seen)
        is not current_white
    )
    assert all(query.search_colors == ["white"] for query in filters_seen)
    assert filters_seen[0].search_colors == ["white"]
