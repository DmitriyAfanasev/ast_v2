import asyncio
from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from app.core.config import Settings
from app.domain.markup import Markup
from app.domain.photo_colors import PhotoColorRequirements
from app.domain.schemas import CarListing, CarSearchFilters
from app.providers.base import ProviderAccessRestricted, ProviderUnavailable
from app.services.leasing_selection import VatStatus
from app.services.leasing_workflow import NoPreparedOffer, PreparedOffer, prepare_offer
from app.services.offer_cards import _analysis_batches
from app.services.photo_review import ReviewedPhotos

FIXED_MARKUP = Markup(Decimal(200_000), Decimal(0))
NO_MARKUP = Markup(Decimal(0), Decimal(0))

pytestmark = pytest.mark.usefixtures("offline_engine_catalog")


def test_complete_match_after_first_thirty_is_prioritized_without_dropping_unknowns() -> None:
    """Полное совпадение идёт первым, а неполные карточки остаются для проверки."""
    filters = CarSearchFilters(brand="Ford", model="Ranger", color="black", power_hp=250)
    base = dict(
        source="auto_ru", brand="Ford", model="Ranger", price=1, currency="RUB", country="RU"
    )
    listings = [
        CarListing(external_id=str(i), color="orange", power_hp=243, **base) for i in range(31)
    ]
    listings.append(CarListing(external_id="partial", color=None, power_hp=250, **base))
    listings.append(CarListing(external_id="match", color="black", power_hp=250, **base))
    batches = _analysis_batches(listings, filters, Decimal(0), NO_MARKUP)
    ranked = [listing for batch, _ in batches for listing in batch]
    assert ranked[0].external_id == "match"
    assert Counter(item.external_id for item in ranked) == Counter(
        item.external_id for item in listings
    )


def test_cheaper_incomplete_summary_is_checked_for_requested_trim() -> None:
    """Дешёвая карточка без описания версии остаётся в начале очереди на проверку."""
    filters = CarSearchFilters(
        brand="Lexus", model="RX300", modification="Black Edition", color="black",
    )
    base = dict(
        source="drom", brand="Lexus", model="RX300", currency="RUB", country="RU", color="black",
    )
    listings = [
        CarListing(external_id="cheap", price=100, **base),
        CarListing(
            external_id="trim",
            price=200,
            extra={"equipment_display": "2.0 AT Black Edition"},
            **base,
        ),
    ]
    first_batch, _ = next(_analysis_batches(listings, filters, Decimal(0), NO_MARKUP))
    assert first_batch[0].external_id == "cheap"


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_cheapest", [False, True, "all", "timeout", "pdf"])
async def test_prepare_offer_selects_cheapest_across_all_candidates(
    monkeypatch: pytest.MonkeyPatch,
    missing_cheapest: bool | str,
) -> None:
    analyzed = []

    async def extract(text: str, client: object) -> CarSearchFilters:
        return CarSearchFilters(brand="Audi", model="A8", max_mileage_km=10000, color="black")

    class Provider:
        async def search(self, filters: CarSearchFilters) -> list[CarListing]:
            return [
                CarListing(
                    source="auto_ru",
                    external_id=str(i),
                    source_url=f"https://example.com/{i}",
                    brand="Audi",
                    model="A8",
                    mileage_km=5000,
                    price=900_000 if i == 5 else 1_000_000 + i * 1000,
                    currency="RUB",
                    country="RU",
                    color="black",
                    year=datetime.now().year,
                    engine_volume_cm3=2000,
                    power_hp=200,
                    fuel_type="petrol",
                    transmission="automatic",
                    description_original="Мощность 200 л.с.",
                    photos=[f"https://example.com/{i}/{n}.jpg" for n in range(4)],
                    equipment=["a", "b", "c"],
                )
                for i in range(6)
            ]

        async def get_listing(self, listing_id: str) -> CarListing:
            return (await self.search(CarSearchFilters()))[int(listing_id)]

    monkeypatch.setattr("app.services.leasing_workflow.extract_request", extract)
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", lambda name: Provider())

    async def analyze(listing, client):
        analyzed.append(listing.external_id)
        if listing.external_id == "0":
            raise RuntimeError("agent unavailable")
        return listing, VatStatus.UNKNOWN

    monkeypatch.setattr("app.services.leasing_workflow.analyze_listing", analyze)

    async def review(
        urls: list[str],
        client: object,
        *,
        colors: PhotoColorRequirements | None = None,
    ) -> ReviewedPhotos:
        """Подтверждает кузов, сохраняя проверку резервной обложки."""
        if colors is not None:
            assert colors.body.allowed == ("black",)
        if missing_cheapest == "timeout" and "/5/" in urls[0]:
            raise TimeoutError
        if missing_cheapest == "all" or (missing_cheapest is True and "/5/" in urls[0]):
            return ReviewedPhotos([None, b"gallery"], verified_body_color="black")
        return ReviewedPhotos([b"fake"], verified_body_color="black")

    monkeypatch.setattr("app.services.leasing_workflow.prepare_reviewed_photos", review)

    monkeypatch.setattr(
        "app.services.leasing_workflow.render_offer",
        lambda candidate, total, images: (
            b"" if missing_cheapest == "pdf" and candidate.listing.external_id == "5"
            else f"{total}".encode()
        ),
    )

    async def run():
        return await prepare_offer(
            "Audi A8",
            Settings(enabled_providers="auto_ru").model_copy(
                update={"leasing_gallery_timeout_seconds": 0.1},
            ),
            Decimal("0.22"),
            FIXED_MARKUP,
        )

    if missing_cheapest == "all":
        with pytest.raises(RuntimeError, match="проверенным основным фото"):
            await run()
        return
    pdf = await run()
    assert "5" in analyzed and len(analyzed) <= 7
    assert max(Counter(analyzed).values()) <= 2
    assert pdf is not None
    assert pdf.pdf == (b"1464000.00" if missing_cheapest else b"1342000.00")
    assert pdf.listing_url == (
        "https://example.com/0" if missing_cheapest else "https://example.com/5"
    )


@pytest.mark.asyncio
async def test_shortlist_uses_five_cheapest_across_sources_and_ignores_recency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """В пределах периода сравнивает пятёрки площадок по цене независимо от свежести."""
    now = datetime.now(UTC)
    analyzed = []

    async def extract(text, client):
        return CarSearchFilters(brand="Audi", model="A8", vehicle_condition="new")

    class Provider:
        def __init__(self, source):
            self.source = source

        async def search(self, filters):
            assert (
                filters.vehicle_condition is None
                and filters.search_max_mileage_km == 1_000
                and filters.sort_by_price
            )
            # Interleave prices so both sources appear among the five cheapest.
            base = 100 if self.source == "auto_ru" else 101
            return [
                CarListing(
                    source=self.source,
                    external_id=str(i),
                    brand="Audi",
                    model="A8",
                    year=now.year,
                    price=base + i * 2,
                    currency="RUB",
                    country="RU",
                    description_original="Авто",
                    # The most expensive Drom listing is the newest.
                    published_at=now
                    - timedelta(days=1 if self.source == "drom" and i == 5 else 12),
                    photos=["https://example.com/a.jpg"],
                    mileage_km=15,
                    equipment=["Климат-контроль"],
                    extra={"vehicle_condition": "new"},
                )
                for i in range(6)
            ]

        async def get_listing(self, listing_id):
            return (
                await self.search(
                    CarSearchFilters(sort_by_price=True, search_max_mileage_km=1_000),
                )
            )[int(listing_id)]

    async def analyze(listing, client):
        analyzed.append((listing.source, listing.external_id))
        return listing, VatStatus.UNKNOWN

    async def review(urls, client):
        return [b"photo"]

    monkeypatch.setattr("app.services.leasing_workflow.extract_request", extract)
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", Provider)
    monkeypatch.setattr("app.services.leasing_workflow.analyze_listing", analyze)
    monkeypatch.setattr("app.services.leasing_workflow.prepare_reviewed_photos", review)
    monkeypatch.setattr(
        "app.services.leasing_workflow.render_offer",
        lambda candidate, total, images: candidate.listing.source.encode(),
    )
    offer = await prepare_offer(
        "текст", Settings(enabled_providers="auto_ru,drom"), Decimal("0.22"), NO_MARKUP
    )
    assert offer is not None and offer.pdf == b"auto_ru"
    assert len(analyzed) <= 11
    assert max(Counter(analyzed).values()) <= 2
    assert {source for source, _ in analyzed} == {"auto_ru", "drom"}
    assert ("drom", "5") not in analyzed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("requested", "mileage", "eligible"),
    [
        (None, 0, True),
        (None, 1, True),
        (None, 10_001, False),
        (15_000, 10_001, False),
        (100, 16, True),
        (100, 101, False),
        (0, 1, False),
    ],
)
async def test_new_car_mileage_limit(
    monkeypatch: pytest.MonkeyPatch,
    requested: int | None,
    mileage: int,
    eligible: bool,
) -> None:
    """Проверяет лимит по умолчанию и явный лимит, когда площадка вернула лишнюю машину."""

    async def extract(text: str, client: object) -> CarSearchFilters:
        """Возвращает параметры запроса с проверяемым лимитом в километрах."""
        return CarSearchFilters(
            brand="Audi",
            model="A8",
            year_from=2025,
            vehicle_condition="new",
            max_mileage_km=requested,
        )

    listing = CarListing(
        source="auto_ru",
        external_id="1",
        brand="Audi",
        model="A8",
        price=100,
        currency="RUB",
        country="RU",
        year=2025,
        mileage_km=None if mileage == 10_000 else mileage,
        description_original="Пробег 10 000 км" if mileage == 10_000 else "",
        photos=["https://example.com/a.jpg"],
        equipment=["Климат-контроль"],
        extra={"vehicle_condition": "new"},
    )

    provider = AsyncMock()
    provider.search.return_value = [listing]
    provider.get_listing.return_value = listing
    if mileage == 10_000:
        # Пробег из текста должен допустить машину при расширении лимита.
        analyzed = listing.model_copy(update={"mileage_km": mileage})
        monkeypatch.setattr(
            "app.services.leasing_workflow.analyze_listing",
            AsyncMock(return_value=(analyzed, VatStatus.UNKNOWN)),
        )

    async def review(urls: list[str], client: object) -> list[bytes]:
        """Возвращает проверенное фото без обращения к сети."""
        return [b"photo"]

    monkeypatch.setattr("app.services.leasing_workflow.extract_request", extract)
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", lambda name: provider)
    monkeypatch.setattr("app.services.leasing_workflow.prepare_reviewed_photos", review)
    monkeypatch.setattr("app.services.leasing_workflow.render_offer", lambda *args: b"pdf")
    result = await prepare_offer(
        "текст",
        Settings(enabled_providers="auto_ru"),
        Decimal("0.22"),
        NO_MARKUP,
    )
    queries = [call.args[0] for call in provider.search.await_args_list]
    limit = min(10_000, requested) if requested is not None else 1_000
    assert queries[0].search_max_mileage_km == min(1_000, limit)
    assert all(query.search_max_mileage_km <= limit for query in queries)
    if mileage <= min(1_000, limit):
        assert len(queries) == 1
    else:
        assert queries[1].search_max_mileage_km == limit
        assert queries[1].search_recent_days == 30
    assert (result is not None) is eligible


@pytest.fixture
def fortuner() -> CarListing:
    """Возвращает базовый Fortuner 2026 года без запрошенной комплектации."""
    return CarListing(
        source="auto_ru",
        external_id="base",
        source_url="https://example.com/base",
        brand="Toyota",
        model="Fortuner",
        year=2026,
        price=12_000_000,
        currency="RUB",
        country="RU",
        published_at=datetime.now(UTC) - timedelta(days=5),
        mileage_km=700,
        color="blue",
        equipment=["Обогрев руля"],
        photos=["https://example.com/photo.jpg"],
        extra={"attributes": {"Комплектация": "Base"}},
    )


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
    monkeypatch: pytest.MonkeyPatch,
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
    monkeypatch.setattr(
        "app.services.leasing_workflow.extract_request",
        AsyncMock(return_value=filters),
    )
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", lambda _: provider)
    monkeypatch.setattr(
        "app.services.leasing_workflow.prepare_reviewed_photos",
        AsyncMock(
            return_value=ReviewedPhotos(
                [b"cover"],
                verified_body_color="black",
                verified_interior_color="beige" if match == "photo" else "white",
            ),
        ),
    )
    monkeypatch.setattr("app.services.leasing_workflow.render_offer", lambda *args: b"pdf")
    offer = await prepare_offer(
        "Чёрная Toyota Fortuner Luxury 2026 на белом",
        Settings(enabled_providers="auto_ru"),
        Decimal(0),
        NO_MARKUP,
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


@pytest.mark.parametrize(
    ("updated_price", "expected_total"),
    [(14_749_999, 14_949_999), (14_750_000, None), (15_000_000, None)],
)
async def test_budget_limit_after_price_refresh(
    monkeypatch: pytest.MonkeyPatch,
    fortuner: CarListing,
    updated_price: int,
    expected_total: int | None,
) -> None:
    """Запрещает даже резервное КП при росте цены с наценкой до 115% бюджета."""
    filters = CarSearchFilters(
        brand="Toyota", model="Fortuner", year_from=2026, budget_rub=13_000_000,
    )
    updated = fortuner.model_copy(update={"price": Decimal(updated_price)})
    provider = AsyncMock()
    provider.search.return_value = [fortuner]
    provider.get_listing.side_effect = [fortuner, updated]
    monkeypatch.setattr(
        "app.services.leasing_workflow.prepare_reviewed_photos",
        AsyncMock(return_value=[b"cover"]),
    )
    monkeypatch.setattr("app.services.leasing_workflow.render_offer", lambda *args: b"pdf")
    ready: list[PreparedOffer] = []
    operation = prepare_offer(
        filters,
        Settings(enabled_providers="auto_ru"),
        Decimal(0),
        FIXED_MARKUP,
        provider_factory=lambda _: provider,
        on_prepared=ready.append,
    )
    if expected_total is None:
        with pytest.raises(NoPreparedOffer, match="выше бюджета на 15%"):
            await operation
        assert not ready
    else:
        offer = await operation
        assert offer and offer.price_rub == expected_total
        assert ready[-1].price_rub == expected_total


@pytest.mark.asyncio
async def test_default_mileage_filters_and_refresh_selected_listing(monkeypatch):
    calls = []

    async def extract(text, client):
        return CarSearchFilters(
            brand="Mazda",
            model="CX-5",
            engine_volume_cm3=2000,
            power_hp=155,
            fuel_type="petrol",
            transmission="automatic",
        )

    class Provider:
        async def search(self, filters):
            calls.append(("filters", filters))
            return [self.listing()]

        def listing(self):
            return CarListing(
                source="auto_ru",
                external_id="1",
                brand="Mazda",
                model="cx_5",
                price=100,
                currency="RUB",
                country="RU",
                year=datetime.now().year,
                mileage_km=5,
                engine_volume_cm3=2000,
                power_hp=155,
                fuel_type="petrol",
                transmission="automatic",
                photos=["https://example.com/photo.jpg"],
            )

        async def get_listing(self, listing_id):
            calls.append(("detail", listing_id))
            car = self.listing()
            if sum(kind == "detail" for kind, _ in calls) > 1:
                car.equipment = ["Климат-контроль"]
            return car

    async def review(urls, client):
        return [b"photo"]

    async def to_thread(fn, *args):
        return fn(*args)

    monkeypatch.setattr("app.services.leasing_workflow.extract_request", extract)
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", lambda name: Provider())
    monkeypatch.setattr("app.services.leasing_workflow.prepare_reviewed_photos", review)
    monkeypatch.setattr("app.services.leasing_workflow.asyncio.to_thread", to_thread)
    monkeypatch.setattr(
        "app.services.leasing_workflow.render_offer",
        lambda candidate, *args: ",".join(candidate.listing.equipment).encode(),
    )
    offer = await prepare_offer(
        "text", Settings(enabled_providers="auto_ru"), Decimal(0), NO_MARKUP
    )
    assert offer is not None and offer.pdf.decode() == "Климат-контроль"
    filters = calls[0][1]
    assert filters.search_max_mileage_km == 1_000 and filters.year_from == datetime.now().year
    assert (
        filters.engine_volume_cm3,
        filters.power_hp,
        filters.fuel_type,
        filters.transmission,
    ) == (2000, 155, "petrol", "automatic")
    assert sum(kind == "detail" for kind, _ in calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("current_white", [False, True])
async def test_unspecified_year_prefers_cheaper_white_previous_year(
    monkeypatch: pytest.MonkeyPatch,
    current_white: bool,
) -> None:
    """Сохраняет приоритет текущего года, если белый вариант там найден."""
    year = datetime.now().year
    filters_seen: list[CarSearchFilters] = []
    cars = [
        CarListing(
            source="drom", external_id=key, source_url=f"https://example.com/{key}",
            brand="Li Auto", model="L7", year=car_year, price=price,
            currency="RUB", country="RU", color=color, mileage_km=0,
            equipment=["Климат-контроль"], photos=[f"https://example.com/{key}.jpg"],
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
                car for car in cars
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

    monkeypatch.setattr("app.services.leasing_workflow.extract_request", extract)
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", lambda _: Provider())
    monkeypatch.setattr("app.services.leasing_workflow.analyze_listing", analyze)
    monkeypatch.setattr(
        "app.services.leasing_workflow.prepare_reviewed_photos",
        AsyncMock(return_value=ReviewedPhotos([b"cover"], verified_body_color="white")),
    )
    monkeypatch.setattr("app.services.leasing_workflow.render_offer", lambda *args: b"pdf")
    offer = await prepare_offer(
        "Ищу белый лисян 7", Settings(enabled_providers="drom"), Decimal(0), NO_MARKUP,
    )
    expected = "current-white" if current_white else "white"
    assert offer is not None and offer.listing_url == f"https://example.com/{expected}"
    assert filters_seen[0].year_from == year
    assert any(query.year_from == year - 1 and query.year_to == year - 1 for query in filters_seen) is not current_white
    assert all(query.search_colors == ["white"] for query in filters_seen)
    assert filters_seen[0].search_colors == ["white"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_call", [1, 2])
@pytest.mark.parametrize(
    "error,expected_calls,success",
    [
        ("temporary", 3, True),
        ("restricted", 2, False),
    ],
)
async def test_listing_detail_retries_transient_failure(
    monkeypatch,
    error,
    expected_calls,
    success,
    failure_call,
):
    listing = CarListing(
        source="drom",
        external_id="1",
        brand="Mazda",
        model="CX-5",
        price=100,
        currency="RUB",
        country="RU",
        year=datetime.now().year,
        mileage_km=5,
        photos=["https://example.com/photo.jpg"],
        equipment=["Климат-контроль"],
    )
    calls = []

    async def extract(text, client):
        return CarSearchFilters(brand="Mazda", model="CX-5")

    class Provider:
        async def search(self, filters):
            return [listing]

        async def get_listing(self, listing_id):
            calls.append(listing_id)
            if len(calls) == failure_call:
                if error == "restricted":
                    raise ProviderAccessRestricted("challenge")
                raise ProviderUnavailable("temporary failure")
            return listing

    async def review(urls, client):
        return [b"photo"]

    async def no_wait(seconds):
        pass

    monkeypatch.setattr("app.services.leasing_workflow.extract_request", extract)
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", lambda name: Provider())
    monkeypatch.setattr("app.services.leasing_workflow.prepare_reviewed_photos", review)
    monkeypatch.setattr("app.services.leasing_workflow.render_offer", lambda *args: b"pdf")
    monkeypatch.setattr("app.services.leasing_workflow.asyncio.sleep", no_wait)
    if success:
        offer = await prepare_offer(
            "text", Settings(enabled_providers="drom"), Decimal(0), NO_MARKUP
        )
        assert offer is not None
    elif failure_call == 1:
        with pytest.raises(RuntimeError, match="не удалось загрузить их карточки"):
            await prepare_offer("text", Settings(enabled_providers="drom"), Decimal(0), NO_MARKUP)
    else:
        with pytest.raises(RuntimeError):
            await prepare_offer("text", Settings(enabled_providers="drom"), Decimal(0), NO_MARKUP)
    assert len(calls) == (1 if error == "restricted" and failure_call == 1 else expected_calls)


@pytest.mark.parametrize(
    ("change", "winner", "total"),
    [
        ("rise", 5, b"1281000.00"),
        ("fall", 5, b"976000.00"),
        ("vat", 5, b"1050000.00"),
        ("vat", 15, b"1150000.00"),
        ("expensive", 0, b"1220000.00"),
    ],
)
async def test_cheapest_after_refresh_can_be_in_next_batch(
    change: str,
    winner: int,
    total: bytes,
    monkeypatch: pytest.MonkeyPatch,
    fortuner: CarListing,
) -> None:
    """Учитывает изменение цены или НДС у машин за пределами первой пятёрки."""
    filters = CarSearchFilters(brand="Toyota", model="Fortuner", year_from=2026, trim="Luxury")
    offers = {
        str(i): fortuner.model_copy(
            update={
                "external_id": str(i),
                "source_url": f"https://example.com/{i}",
                "price": Decimal(1_000_000 + i * 10_000),
                "photos": [f"https://example.com/{i}.jpg"],
            },
        )
        for i in range(16 if change == "expensive" else winner + 1)
    }
    seen: set[str] = set()

    async def detail(key: str) -> CarListing:
        """Меняет предложение только при независимой проверке перед выбором."""
        if key in seen:
            if change == "rise" and key != "5":
                return offers[key].model_copy(update={"price": Decimal(2_000_000)})
            if change == "fall" and key in {"0", "5"}:
                price = 1_005_000 if key == "0" else 800_000
                return offers[key].model_copy(update={"price": Decimal(price)})
            if change == "vat" and key == str(winner):
                return offers[key].model_copy(
                    update={"description_original": "Цена с НДС"},
                )
        seen.add(key)
        return offers[key]

    analyzed: set[str] = set()

    async def analyze(car: CarListing, client: object) -> tuple[CarListing, VatStatus]:
        """Оставляет исходные данные без обращения к модели."""
        analyzed.add(car.external_id)
        return car, VatStatus.UNKNOWN

    provider = AsyncMock()
    provider.search.side_effect = [[], [], list(offers.values())]
    provider.get_listing.side_effect = detail
    monkeypatch.setattr("app.services.leasing_workflow.extract_request", AsyncMock(return_value=filters))
    monkeypatch.setattr("app.services.leasing_workflow.analyze_listing", analyze)
    review = AsyncMock(return_value=[b"cover"])
    monkeypatch.setattr("app.services.leasing_workflow.prepare_reviewed_photos", review)
    monkeypatch.setattr(
        "app.services.leasing_workflow.render_offer",
        lambda car, total, photos: str(total).encode(),
    )
    ready: list[PreparedOffer] = []
    offer = await prepare_offer(
        "Fortuner Luxury", Settings(enabled_providers="auto_ru"), Decimal("0.22"), NO_MARKUP,
        provider_factory=lambda name: provider,
        on_prepared=ready.append,
    )
    assert offer and offer.listing_url == f"https://example.com/{winner}"
    assert ready[-1] == offer
    assert offer.pdf == total
    if change == "expensive":
        assert "15" in seen and "15" not in analyzed
        assert all(call.args[0] != offers["15"].photos for call in review.await_args_list)


async def test_all_prices_arrive_before_details_and_drom_refreshes_once(
    monkeypatch: pytest.MonkeyPatch,
    fortuner: CarListing,
) -> None:
    """Ждёт цены всех площадок и обновляет уже подробный Дром перед КП."""
    search_done = asyncio.Event()
    auto = AsyncMock()
    auto.search.return_value = [fortuner]
    drom = AsyncMock()
    lower = fortuner.model_copy(
        update={
            "source": "drom", "price": Decimal(1000000), "source_url": "https://example.com/drom",
            "photos": ["https://example.com/previous.jpg"],
            "extra": {"details_fetched_at": datetime.now(UTC).isoformat()},
        },
    )

    async def auto_detail(key: str) -> CarListing:
        """Проверяет, что цены Дрома уже доступны перед загрузкой карточек."""
        assert search_done.is_set()
        return fortuner

    async def drom_search(filters: CarSearchFilters) -> list[CarListing]:
        """Отмечает завершение выдачи Дрома для общего отбора по цене."""
        await asyncio.sleep(0.01)
        search_done.set()
        return [lower]

    async def analyze(car: CarListing, client: object) -> tuple[CarListing, VatStatus]:
        """Не изменяет загруженную карточку."""
        return car, VatStatus.UNKNOWN

    auto.get_listing.side_effect = auto_detail
    drom.search.side_effect = drom_search
    drom.get_listing.return_value = lower.model_copy(
        update={"price": Decimal(1100000), "photos": ["https://example.com/current.jpg"], "extra": {}},
    )
    filters = CarSearchFilters(brand="Toyota", model="Fortuner", year_from=2026)
    monkeypatch.setattr("app.services.leasing_workflow.extract_request", AsyncMock(return_value=filters))
    monkeypatch.setattr("app.services.leasing_workflow.analyze_listing", analyze)
    reviewed: list[str] = []

    async def review(urls: list[str], client: object) -> list[bytes]:
        """Фиксирует проверенные галереи после обновления цены и фотографий."""
        reviewed.extend(urls)
        return [urls[0].encode()]

    monkeypatch.setattr("app.services.leasing_workflow.prepare_reviewed_photos", review)
    monkeypatch.setattr(
        "app.services.leasing_workflow.render_offer",
        lambda car, total, photos: str(total).encode() + b" " + photos[0],
    )
    async with asyncio.timeout(3):
        offer = await prepare_offer(
            "Fortuner", Settings(enabled_providers="auto_ru,drom"), Decimal(0), NO_MARKUP,
            provider_factory={"auto_ru": auto, "drom": drom}.__getitem__,
        )
    assert offer and offer.listing_url == lower.source_url
    assert offer.pdf == b"1100000.00 https://example.com/current.jpg"
    assert drom.get_listing.await_count == 1
    assert reviewed == ["https://example.com/current.jpg"]


@pytest.mark.parametrize("removed", ["vat", "photos", "equipment"])
async def test_refresh_does_not_restore_missing_evidence(
    monkeypatch: pytest.MonkeyPatch,
    fortuner: CarListing,
    removed: str,
) -> None:
    """Старые сведения не подтверждают НДС, оснащение или обложку."""
    async def analyze(car: CarListing, client: object) -> tuple[CarListing, VatStatus]:
        """Оставляет признаки НДС и оснащение из проверяемой версии объявления."""
        return car, VatStatus.UNKNOWN

    monkeypatch.setattr("app.services.leasing_workflow.analyze_listing", analyze)
    fortuner.description_original = "Цена с НДС"
    fresh = fortuner.model_copy(
        update={"description_original": ""} if removed == "vat" else {removed: []},
    )
    provider = AsyncMock()
    provider.search.return_value = [fortuner]
    provider.get_listing.side_effect = [fortuner, fresh]
    monkeypatch.setattr(
        "app.services.leasing_workflow.extract_request",
        AsyncMock(return_value=CarSearchFilters(year_from=2026)),
    )

    async def review(urls: list[str], client: object) -> list[bytes]:
        """Принимает только имеющееся фото."""
        return [b"ok"] if urls else []

    monkeypatch.setattr("app.services.leasing_workflow.prepare_reviewed_photos", review)
    monkeypatch.setattr(
        "app.services.leasing_workflow.render_offer",
        lambda car, total, photos: str(total).encode(),
    )
    operation = prepare_offer(
        "Fortuner", Settings(enabled_providers="auto_ru"), Decimal("0.22"), NO_MARKUP,
        provider_factory=lambda name: provider,
    )
    if removed == "vat":
        offer = await operation
        assert offer and offer.pdf == b"14640000.00"
    else:
        reason = "оснащение" if removed == "equipment" else "фото"
        with pytest.raises(NoPreparedOffer, match=reason):
            await operation


async def test_updated_drom_card_reopens_previously_rejected_listing(
    monkeypatch: pytest.MonkeyPatch,
    fortuner: CarListing,
) -> None:
    """Смена комплектации и цены в подробной выдаче возвращает машину в подбор."""
    filters = CarSearchFilters(brand="Toyota", model="Fortuner", year_from=2026, trim="Luxury")
    fortuner.source = "drom"
    fortuner.extra["details_fetched_at"] = datetime.now(UTC).isoformat()
    fresh = fortuner.model_copy(
        update={
            "price": Decimal(800_000),
            "description_original": "Цена с НДС",
            "equipment": ["Камера"],
            "extra": {
                "attributes": {"Комплектация": "Luxury", "Продажа с НДС": "Да"},
                "details_fetched_at": datetime.now(UTC).isoformat(),
            },
        },
    )
    provider = AsyncMock()
    provider.search.side_effect = [[fortuner], [fresh], [], [], []]
    monkeypatch.setattr(
        "app.services.leasing_workflow.analyze_listing",
        AsyncMock(return_value=(fresh, VatStatus.INCLUDED)),
    )
    provider.get_listing.return_value = fresh
    monkeypatch.setattr(
        "app.services.leasing_workflow.extract_request", AsyncMock(return_value=filters),
    )
    monkeypatch.setattr(
        "app.services.leasing_workflow.prepare_reviewed_photos", AsyncMock(return_value=[b"cover"]),
    )
    monkeypatch.setattr(
        "app.services.leasing_workflow.render_offer",
        lambda car, total, photos: f"{total} {car.listing.equipment[0]}".encode(),
    )
    offer = await prepare_offer(
        "Fortuner Luxury", Settings(enabled_providers="drom"), Decimal("0.22"), NO_MARKUP,
        provider_factory=lambda name: provider,
    )
    assert offer and offer.listing_url == fresh.source_url
    assert offer.pdf == "800000.00 Камера".encode()
    assert provider.search.await_count == 2
