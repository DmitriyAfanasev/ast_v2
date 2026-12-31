
import pytest
from app.domain.offer_calculation import VatStatus
from app.domain.schemas import CarListing, CarSearchFilters
from app.offers.search.attempts import offer_search_attempts
from app.offers.search.mileage import apply_mileage_default
from app.offers.selection.ranking import score_listing
from app.providers.base import matches
from support.offers import candidate


@pytest.mark.parametrize(
    ("engine", "grade", "accepted"),
    [
        ("бензин, 2.0 л, гибрид", "", True),
        ("3.0 л, гибрид", "АИ-95", True),
        ("дизель, гибрид", "ДТ", False),
        ("бензин, гибрид", "ДТ", False),
        ("гибрид", "", False),
    ],
)
def test_petrol_hybrid_needs_consistent_engine_evidence(
    engine: str,
    grade: str,
    accepted: bool,
) -> None:
    """Учитывает только подтверждённое топливо и не меняет тип силовой установки."""
    car = candidate(1, 1_000_000, 0, VatStatus.UNKNOWN).listing
    car.fuel_type = "hybrid"
    car.description_original = "В продаже также бензиновые машины"
    car.extra = {"attributes": {"Двигатель": engine}, "catalog_specs": {"Марка топлива": grade}}
    filters = CarSearchFilters(fuel_type="petrol")
    assert matches(car, filters) is accepted
    assert (score_listing(car, filters) is not None) is accepted
    assert score_listing(car, CarSearchFilters(fuel_type="hybrid")) is not None
    assert score_listing(car, CarSearchFilters(fuel_type="diesel")) is None
    assert car.fuel_type == "hybrid"


def test_mileage_default_preserves_explicit_limit() -> None:
    assert apply_mileage_default(CarSearchFilters()).max_mileage_km == 10000
    assert apply_mileage_default(CarSearchFilters(max_mileage_km=15000)).max_mileage_km == 15000
    assert apply_mileage_default(CarSearchFilters(vehicle_condition="used")).max_mileage_km == 10000
    assert (
        apply_mileage_default(CarSearchFilters(vehicle_condition="used", max_mileage_km=20000))
        .max_mileage_km == 20000
    )
    used = apply_mileage_default(
        CarSearchFilters(brand="Zeekr", model="8X", vehicle_condition="used")
    )
    assert next(offer_search_attempts(used)).max_mileage_km == 10000
    explicit = CarSearchFilters(
        brand="Zeekr", model="8X", vehicle_condition="used", max_mileage_km=20000
    )
    assert next(offer_search_attempts(explicit)).max_mileage_km == 20000


def test_new_vehicle_matches_low_mileage():
    listing = CarListing(
        source="drom",
        external_id="1",
        brand="Lexus",
        model="RX",
        price=100,
        currency="RUB",
        country="RU",
        mileage_km=100,
        extra={"vehicle_condition": "new"},
    )
    filters = CarSearchFilters(brand="Lexus", model="RX", vehicle_condition="new")
    assert score_listing(listing, filters) is not None
    assert (
        score_listing(listing.model_copy(update={"extra": {"vehicle_condition": "used"}}), filters)
        is not None
    )
    assert score_listing(listing.model_copy(update={"mileage_km": None}), filters) is not None


def test_used_vehicle_accepts_recorded_mileage_without_used_label() -> None:
    """Принимает подтверждённый пробег б/у машины без метки, отклоняя явную новую."""
    listing = CarListing(
        source="drom",
        external_id="used",
        brand="Zeekr",
        model="8X",
        price=8_000_000,
        currency="RUB",
        country="RU",
        mileage_km=5_000,
    )
    filters = CarSearchFilters(brand="Zeekr", model="8X", vehicle_condition="used")
    assert score_listing(listing, filters) is not None
    assert score_listing(listing.model_copy(update={"extra": {"vehicle_condition": "new"}}), filters) is None
    assert score_listing(listing.model_copy(update={"mileage_km": None}), filters) is None


def test_required_drive_must_be_present_and_match() -> None:
    listing = candidate(1, 2000000, 0, VatStatus.UNKNOWN).listing
    filters = CarSearchFilters(drive="полный")
    assert score_listing(listing, filters) is None
    for drive in ("4WD", "AWD", "полный"):
        with_drive = listing.model_copy(update={"extra": {"attributes": {"Привод": drive}}})
        assert score_listing(with_drive, filters) is not None
    front_drive = listing.model_copy(update={"extra": {"attributes": {"Привод": "передний"}}})
    assert score_listing(front_drive, filters) is None


def test_minimum_year_is_a_requirement_not_a_preference() -> None:
    listing = candidate(1, 2000000, 0, VatStatus.UNKNOWN).listing
    filters = CarSearchFilters(year_from=2025)
    assert score_listing(listing.model_copy(update={"year": 2024}), filters) is None
    assert score_listing(listing.model_copy(update={"year": 2025}), filters) == 0
    assert score_listing(listing.model_copy(update={"year": 2026}), filters) == 0
    exact = filters.model_copy(update={"year_to": 2025})
    assert score_listing(listing.model_copy(update={"year": 2026}), exact) is None


def test_requested_power_is_minimum() -> None:
    """При заданной мощности подходят автомобили не слабее указанного значения."""
    listing = candidate(1, 2_000_000, 1, VatStatus.UNKNOWN).listing
    filters = CarSearchFilters(power_hp=200)
    assert score_listing(listing.model_copy(update={"power_hp": 200}), filters) is not None
    assert score_listing(listing.model_copy(update={"power_hp": 220}), filters) is not None
    assert score_listing(listing.model_copy(update={"power_hp": 199}), filters) is None
    assert score_listing(listing.model_copy(update={"power_hp": None}), filters) is None
    assert matches(listing.model_copy(update={"power_hp": 220}), filters)
    assert not matches(listing.model_copy(update={"power_hp": 199}), filters)
    assert matches(listing.model_copy(update={"power_hp": None}), filters, allow_missing=True)
    assert not matches(listing.model_copy(update={"power_hp": None}), filters)


def test_missing_facts_are_rejected_only_when_required() -> None:
    listing = candidate(1, 35990000, 0, VatStatus.UNKNOWN).listing.model_copy(
        update={"brand": "Lamborghini", "model": "Urus", "year": 2025, "city": "Москва"}
    )
    filters = CarSearchFilters(
        brand="Lamborghini",
        model="Urus",
        city="Москва",
        year_from=2025,
        year_to=2025,
        preferences="зелёный или чёрный",
    )
    assert score_listing(listing, filters) is not None
    assert score_listing(listing.model_copy(update={"city": "Владивосток"}), filters) is None
    assert score_listing(listing, filters.model_copy(update={"max_mileage_km": 10000})) is not None
    assert score_listing(listing, filters.model_copy(update={"engine_volume_cm3": 4000})) is None


def test_russian_automatic_transmission_matches_listing() -> None:
    """Сохраняет широкую группу АКПП и проверяет явный перечень на обоих этапах."""
    listing = candidate(1, 2000000, 0, VatStatus.UNKNOWN).listing.model_copy(
        update={"transmission": "automatic"}
    )
    filters = CarSearchFilters(transmission="автоматическая")
    assert score_listing(listing, filters) is not None
    assert score_listing(listing.model_copy(update={"transmission": "manual"}), filters) is None
    robot = listing.model_copy(update={"transmission": "robot"})
    assert score_listing(robot, filters) is not None
    assert matches(robot, filters)
    assert score_listing(listing, CarSearchFilters(transmission="robot")) is None
    assert score_listing(robot, CarSearchFilters(transmission="robot")) is not None

    cvt = listing.model_copy(update={"transmission": "cvt"})
    assert matches(cvt, filters)
    for requested in ("automatic или robot", "automatic or robot", "АКПП / DSG", "автомат либо робот"):
        alternatives = CarSearchFilters(transmission=requested)
        for actual, accepted in (
            ("automatic", True),
            ("robot", True),
            ("manual", False),
            ("cvt", False),
            (None, False),
        ):
            car = listing.model_copy(update={"transmission": actual})
            assert matches(car, alternatives) is accepted
            assert (score_listing(car, alternatives) is not None) is accepted
    assert not matches(robot, CarSearchFilters(transmission="не робот или механика"))


def test_engine_displacement_uses_requested_minimum() -> None:
    """Объём не ниже заданного подходит, меньший и неизвестный отклоняются."""
    listing = candidate(1, 2000000, 0, VatStatus.UNKNOWN).listing.model_copy(
        update={"extra": {"engine_volume_display": "3,0 л"}}
    )
    assert score_listing(listing, CarSearchFilters(engine_volume_cm3=3000)) is not None
    assert score_listing(listing, CarSearchFilters(engine_volume_cm3=2000)) is not None
    assert score_listing(listing, CarSearchFilters(engine_volume_cm3=3001)) is None
    minimum = CarSearchFilters(engine_volume_cm3=3000)
    assert score_listing(listing.model_copy(update={"extra": {}}), minimum) is None
    assert matches(listing.model_copy(update={"engine_volume_cm3": 3500}), minimum)
    assert not matches(listing.model_copy(update={"engine_volume_cm3": 2999}), minimum)
