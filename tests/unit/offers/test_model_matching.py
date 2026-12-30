
import pytest
from app.domain.offer_calculation import VatStatus
from app.domain.schemas import CarListing, CarSearchFilters
from app.offers.selection.ranking import score_listing
from support.offers import candidate


def test_lexus_rx300_matches_both_marketplace_model_names() -> None:
    listing = candidate(1, 2000000, 0, VatStatus.UNKNOWN).listing.model_copy(
        update={
            "brand": "Lexus",
            "model": "RX300",
            "title": "Lexus RX300",
            "extra": {"equipment_display": "2.0 AT 4WD Black Edition"},
        }
    )
    filters = CarSearchFilters(brand="Lexus", model="RX", modification="300 Black Edition")
    assert score_listing(listing, filters) is not None
    assert (
        score_listing(listing, filters.model_copy(update={"modification": "350 Black Edition"}))
        is None
    )
    auto = listing.model_copy(update={"model": "RX", "title": "Lexus RX 300 V"})
    assert (
        score_listing(
            auto, CarSearchFilters(brand="Lexus", model="RX300", modification="Black Edition")
        )
        is not None
    )
    assert (
        score_listing(
            auto.model_copy(update={"title": "Lexus RX 350 V"}),
            CarSearchFilters(brand="Lexus", model="RX300"),
        )
        is None
    )


def test_model_badge_matching_is_independent_of_brand() -> None:
    listing = candidate(1, 2000000, 0, VatStatus.UNKNOWN).listing.model_copy(
        update={
            "brand": "Mercedes-Benz",
            "model": "GLC300",
            "title": "Mercedes-Benz GLC300",
            "extra": {"equipment_display": "Sport"},
        }
    )
    assert (
        score_listing(
            listing, CarSearchFilters(brand="Mercedes-Benz", model="GLC", modification="300 Sport")
        )
        is not None
    )
    assert (
        score_listing(
            listing, CarSearchFilters(brand="Mercedes-Benz", model="GLC", modification="350 Sport")
        )
        is None
    )


def test_mercedes_g63_amg_accepts_amg_section_listing() -> None:
    """Принимает карточку G-Class AMG для запроса G 63 AMG и отвергает обычный G-Class."""
    listing = candidate(1, 30_000_000, 0, VatStatus.UNKNOWN).listing.model_copy(
        update={
            "source": "auto_ru",
            "brand": "Mercedes-Benz",
            "model": "g_klasse_amg",
            "title": "Mercedes-Benz G-Класс AMG 63 AMG",
            "extra": {"equipment_display": ""},
        }
    )
    filters = CarSearchFilters(brand="Mercedes-Benz", model="G", modification="G 63 AMG")
    assert score_listing(listing, filters) is not None
    ordinary = listing.model_copy(
        update={
            "model": "g_klasse",
            "title": "Mercedes-Benz G-Класс 450 d",
        }
    )
    assert score_listing(ordinary, filters) is None


@pytest.mark.parametrize(
    ("source", "model", "title", "attributes"),
    [
        ("auto_ru", "gle_klasse", "Mercedes-Benz GLE 450 d II (V167) Рестайлинг 2", {}),
        (
            "drom",
            "GLE-Class",
            "Mercedes-Benz GLE-Class",
            {"Поколение": "2 поколение, 2 рестайлинг"},
        ),
    ],
)
def test_gle_restyling_matches_platform_model_and_generation(
    source: str,
    model: str,
    title: str,
    attributes: dict[str, str],
) -> None:
    """Принимает GLE со вторым рестайлингом на обеих площадках."""
    listing = candidate(1, 2000000, 0, VatStatus.UNKNOWN).listing.model_copy(
        update={
            "source": source,
            "brand": "Mercedes-Benz",
            "model": model,
            "title": title,
            "year": 2026,
            "extra": {"attributes": attributes},
        }
    )
    filters = CarSearchFilters(brand="Mercedes-Benz", model="GLE рестайлинг", year_from=2026)
    assert score_listing(listing, filters) is not None
    assert score_listing(listing, filters.model_copy(update={"restyling": 2})) is not None
    assert score_listing(listing, filters.model_copy(update={"restyling": 1})) is None
    assert score_listing(listing.model_copy(update={"model": "GLE Coupe"}), filters) is None
    without_restyling = listing.model_copy(update={"title": "Mercedes-Benz GLE", "extra": {}})
    assert score_listing(without_restyling, filters) is None


def test_modification_must_be_present_in_listing() -> None:
    listing = candidate(1, 2000000, 0, VatStatus.UNKNOWN).listing.model_copy(
        update={"brand": "BMW", "model": "X6", "title": "BMW X6 40d"}
    )
    filters = CarSearchFilters(brand="BMW", model="X6", modification="40d")
    assert score_listing(listing, filters) is not None
    assert score_listing(listing.model_copy(update={"title": "BMW X6 30d"}), filters) is None


def test_modification_can_span_title_and_equipment() -> None:
    listing = candidate(1, 2000000, 0, VatStatus.UNKNOWN).listing.model_copy(
        update={
            "brand": "Lexus",
            "model": "LX",
            "title": "Lexus LX 700h IV, 2026",
            "extra": {"equipment_display": "Boundary"},
        }
    )
    filters = CarSearchFilters(brand="Lexus", model="LX", modification="700h Boundary")
    assert score_listing(listing, filters) is not None
    assert (
        score_listing(listing.model_copy(update={"extra": {"equipment_display": "VIP"}}), filters)
        is None
    )
    assert (
        score_listing(listing.model_copy(update={"title": "Lexus LX 600 IV, 2026"}), filters)
        is None
    )


def test_bmw_x3_long_name_requires_matching_badge_and_generation() -> None:
    listing = candidate(1, 2000000, 0, VatStatus.UNKNOWN).listing.model_copy(
        update={
            "brand": "BMW",
            "model": "X3",
            "extra": {
                "equipment_display": "xDrive30Li AT Premium M Sport",
                "attributes": {"Поколение": "4 поколение"},
            },
        }
    )
    filters = CarSearchFilters(brand="BMW", model="X3", modification="Long 30L xDrive IV")
    assert score_listing(listing, filters) is not None
    assert (
        score_listing(
            listing.model_copy(
                update={
                    "extra": {
                        "equipment_display": "xDrive30Li AT",
                        "attributes": {"Поколение": "3 поколение"},
                    }
                }
            ),
            filters,
        )
        is None
    )
    assert (
        score_listing(
            listing.model_copy(
                update={
                    "extra": {
                        "equipment_display": "xDrive25Li AT",
                        "attributes": {"Поколение": "4 поколение"},
                    }
                }
            ),
            filters,
        )
        is None
    )
    assert (
        score_listing(
            listing.model_copy(update={"extra": {"equipment_display": "xDrive30Li AT"}}), filters
        )
        is None
    )


def test_auto_ru_model_slug_matches_requested_model():
    listing = CarListing(
        source="auto_ru",
        external_id="1",
        brand="Mazda",
        model="cx_5",
        price=2_800_000,
        currency="RUB",
        country="RU",
    )
    assert score_listing(listing, CarSearchFilters(brand="Mazda", model="CX-5")) is not None
    assert score_listing(listing, CarSearchFilters(brand="Mazda", model="CX-50")) is None


@pytest.mark.parametrize(
    ("model", "title", "trim", "matches"),
    [
        ("E-Class", "Mercedes-Benz E-Class", "E 300 AT 4MATIC", True),
        ("e_klasse", "Mercedes-Benz Е-Класс 350 VI", "", True),
        ("E-Class", "Mercedes-Benz E-Class", "Mercedes-Benz E-Класс VI (W214) 300 2.0 AT", True),
        ("E-Class", "Mercedes-Benz E-Class", "E 200 AT", False),
        ("E-Class", "Mercedes-Benz E-Class", "E 300e AT", False),
        ("E-Class", "Mercedes-Benz E-Класс 300 VI", "E 300 de AT", False),
        ("E-Class", "Mercedes-Benz E-Class", "", False),
    ],
)
def test_e_class_requires_structured_badge_confirmation(
    model: str,
    title: str,
    trim: str,
    matches: bool,
) -> None:
    """Проверяет допустимые индексы по карточке и игнорирует упоминание в описании."""
    listing = CarListing(
        source="drom",
        external_id="example",
        country="RU",
        brand="Mercedes-Benz",
        model=model,
        title=title,
        price=9_000_000,
        currency="RUB",
        description_original="Сравним с E 300. Цена 300.",
        extra={"equipment_display": trim},
    )
    filters = CarSearchFilters(
        brand="Mercedes-Benz",
        model="E-Class",
        modification="E 300 или E 350",
    )
    assert (score_listing(listing, filters) is not None) is matches
