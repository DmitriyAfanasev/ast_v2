from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from app.domain.markup import Markup
from app.domain.offer_calculation import calculate_offer
from app.domain.schemas import CarListing, CarSearchFilters
from app.providers.base import matches
from app.services.leasing_selection import (
    LeasingCandidate,
    VatStatus,
    apply_mileage_default,
    explicit_price_vat,
    final_price,
    listing_vat,
    offer_search_attempts,
    score_listing,
    select_candidate,
)
from app.services.modification_review import ModificationDecision, ModificationReview

FIXED_MARKUP = Markup(Decimal(200_000), Decimal(0))
NO_MARKUP = Markup(Decimal(0), Decimal(0))


def candidate(
    number: int,
    price: int,
    score: int,
    vat: VatStatus,
) -> LeasingCandidate:
    listing = CarListing(
        source="test",
        external_id=str(number),
        brand="Audi",
        model="A8",
        price=price,
        currency="RUB",
        country="RU",
    )
    return LeasingCandidate(listing, vat, Decimal(score))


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


def test_price_and_unknown_vat() -> None:
    included = candidate(1, 2_000_000, 1, VatStatus.INCLUDED)
    excluded = candidate(2, 2_000_000, 1, VatStatus.EXCLUDED)
    assert final_price(included, Decimal("0.22"), FIXED_MARKUP) == Decimal(2_200_000)
    assert final_price(excluded, Decimal("0.22"), FIXED_MARKUP) == Decimal(2_684_000)
    unknown = candidate(3, 2_000_000, 1, VatStatus.UNKNOWN)
    assert final_price(unknown, Decimal("0.22"), FIXED_MARKUP) == Decimal(2_684_000)
    for item in (included, excluded, unknown):
        calculation = calculate_offer(item.listing.price, item.vat, Decimal("0.22"), FIXED_MARKUP)
        assert calculation.vat_status == item.vat
        assert calculation.applied_vat_rate == (None if item is included else Decimal("0.22"))
        assert calculation.added_vat_rub == (0 if item is included else 484_000)


@pytest.mark.parametrize(
    ("text", "expected", "quote"),
    [
        ("Цeна укaзанa c НДС 22%", VatStatus.INCLUDED, "Цeна укaзанa c НДС"),
        ("Цeна укaзанa бeз HДC", VatStatus.EXCLUDED, "Цeна укaзанa бeз HДC"),
        (
            "НДС 22% включен в стоимость автомобиля",
            VatStatus.INCLUDED,
            "НДС 22% включен в стоимость",
        ),
        ("Полный НДС уже включён в цену", VatStatus.INCLUDED, "НДС уже включён в цену"),
        (
            "НДС уже включен в указанную сумму",
            VatStatus.INCLUDED,
            "НДС уже включен в указанную сумму",
        ),
        ("Возможна продажа с НДС", VatStatus.UNKNOWN, ""),
        (
            "Стоимость указана без НДС.\nАвтомобиль можно приобрести:\n"
            "✔️за наличные\n✔️с полным НДС\n✔️на юридическое лицо\n✔️в кредит\n✔️в лизинг",
            VatStatus.EXCLUDED, "Стоимость указана без НДС",
        ),
        ("Цена без НДС. Цена с полным НДС 18 000 000 ₽.", VatStatus.UNKNOWN, ""),
        ("Возможно, НДС включен в стоимость", VatStatus.UNKNOWN, ""),
        ("Вoзможна цeна c НДС", VatStatus.UNKNOWN, ""),
        ("Цена с НДС. Цeна бeз HДC по запросу", VatStatus.UNKNOWN, ""),
    ],
)
def test_vat_with_mixed_alphabets(text: str, expected: VatStatus, quote: str) -> None:
    """Смешанные алфавиты не скрывают оговорки и не меняют исходную цитату."""
    assert explicit_price_vat(text) == (expected, quote)


def test_vat_label_in_listing_attributes() -> None:
    """Одна метка продажи с НДС не подтверждает включение налога в цену."""
    listing = candidate(1, 8_990_000, 0, VatStatus.UNKNOWN).listing.model_copy(
        update={"extra": {"attributes": {"Продажа с НДС": "Возможен вычет"}}}
    )
    assert listing_vat(listing) == VatStatus.UNKNOWN
    assert final_price(
        LeasingCandidate(listing, listing_vat(listing), Decimal(0)),
        Decimal("0.22"),
        FIXED_MARKUP,
    ) == Decimal(11_211_800)
    assert (
        listing_vat(listing.model_copy(update={"description_original": "без НДС"}))
        == VatStatus.UNKNOWN
    )
    assert listing_vat(
        listing.model_copy(update={"description_original": "Доступна продажа с НДС"}),
    ) == VatStatus.UNKNOWN
    description = (
        "Стоимость указана без НДС. Автомобиль можно приобрести: "
        "✔️за наличные ✔️с полным НДС ✔️на юридическое лицо ✔️в кредит ✔️в лизинг"
    )
    assert listing_vat(
        listing.model_copy(update={"description_original": description}),
    ) == VatStatus.EXCLUDED


def test_camry_badge_alone_adds_vat_to_price_and_markup() -> None:
    """Для метки без подтверждения НДС добавляет налог по согласованному правилу."""
    listing = candidate(1, 3_999_900, 0, VatStatus.UNKNOWN).listing.model_copy(
        update={"extra": {"attributes": {"Продажа с НДС": "Возможен вычет"}}},
    )
    result = final_price(
        LeasingCandidate(listing, listing_vat(listing), Decimal(0)),
        Decimal("0.22"),
        FIXED_MARKUP,
    )
    assert result == Decimal("5123878.00")


def test_vat_amount_conflicting_with_listing_price_is_unknown() -> None:
    """Не относит отдельную цену с НДС к другой сумме в шапке объявления."""
    listing = candidate(1, 12_600_000, 0, VatStatus.UNKNOWN).listing.model_copy(
        update={
                "description_original": "Цена: 15 372 000 ₽ с НДС.",
            "extra": {"attributes": {"Продажа с НДС": "Возможен вычет"}},
        },
    )
    assert listing_vat(listing) == VatStatus.UNKNOWN
    updated = listing.model_copy(update={"price": Decimal(15_372_000)})
    assert listing_vat(updated) == VatStatus.INCLUDED
    updated = listing.model_copy(update={
        "description_original": "Полный НДС включён в цену 15 372 000 рублей.",
    })
    assert listing_vat(updated) == VatStatus.UNKNOWN


def test_price_explicitly_excludes_vat_with_accounting_wording() -> None:
    listing = candidate(1, 14_878_000, 0, VatStatus.UNKNOWN).listing.model_copy(
        update={
            "description_original": "☑️Новый автомобиль\n☑️Цена указана без учёта НДС\n☑️Лизинг",
        }
    )
    assert listing_vat(listing) == VatStatus.EXCLUDED
    assert final_price(
        LeasingCandidate(listing, listing_vat(listing), Decimal(0)),
        Decimal("0.22"),
        FIXED_MARKUP,
    ) == Decimal("18395160.00")
    assert (
        listing_vat(
            listing.model_copy(
                update={
                    "description_original": "Возможна цена без учета НДС",
                }
            )
        )
        == VatStatus.UNKNOWN
    )


def test_cheapest_among_all_matches_before_preference_score() -> None:
    values = [candidate(i, 1000 + i, 10 - i, VatStatus.INCLUDED) for i in range(5)]
    values.append(candidate(5, 1, 3, VatStatus.INCLUDED))
    values += [candidate(6, 1, 4, VatStatus.INCLUDED), candidate(7, 100_000, 20, VatStatus.UNKNOWN)]
    result = select_candidate(values, vat_rate=Decimal("0.22"), markup=NO_MARKUP)
    assert result is not None and result.listing.external_id == "6"


@pytest.mark.parametrize("premium", [0, 1, 20_000])
def test_default_colors_never_override_price_or_score(premium: int) -> None:
    """Без пожеланий клиента чёрный цвет не даёт преимущества даже при равных ценах."""
    black = candidate(1, 5_000_000 + premium, 0, VatStatus.INCLUDED)
    red = candidate(2, 5_000_000, 1, VatStatus.INCLUDED)
    black.listing.color = "black"
    red.listing.color = "red"
    assert select_candidate([black, red], vat_rate=Decimal(0), markup=Markup()) == red


@pytest.mark.parametrize(
    ("purchase", "total"),
    [(5_000_000, 5_300_000), (10_000_000, 10_300_000), (15_000_000, 15_450_000)],
)
def test_offer_markup(purchase: int, total: int) -> None:
    """Проверяет минимум, точку перехода и процент от закупки по Т-18."""
    item = candidate(1, purchase, 0, VatStatus.INCLUDED)
    assert final_price(item, Decimal("0.22"), Markup()) == total


def test_optional_blue_color_scores_normalized_listing_without_excluding_other_colors():
    filters = CarSearchFilters(brand="Ford", model="F-150", preferences="Желательно синий цвет")
    base = CarListing(
        source="drom",
        external_id="1",
        brand="Ford",
        model="F150",
        price=100,
        currency="RUB",
        country="RU",
        color="синий",
    )
    blue_score = score_listing(base, filters)
    green_score = score_listing(base.model_copy(update={"color": "green"}), filters)
    assert blue_score == 1
    assert green_score == 0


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


def test_minimum_year_is_a_requirement_not_a_preference() -> None:
    listing = candidate(1, 2000000, 0, VatStatus.UNKNOWN).listing
    filters = CarSearchFilters(year_from=2025)
    assert score_listing(listing.model_copy(update={"year": 2024}), filters) is None
    assert score_listing(listing.model_copy(update={"year": 2025}), filters) == 0
    assert score_listing(listing.model_copy(update={"year": 2026}), filters) == 0
    exact = filters.model_copy(update={"year_to": 2025})
    assert score_listing(listing.model_copy(update={"year": 2026}), exact) is None


def test_score_and_vat() -> None:
    listing = candidate(1, 2_000_000, 1, VatStatus.UNKNOWN).listing.model_copy(
        update={
            "mileage_km": 9000,
            "color": "black",
            "description_original": "Цена с НДС",
            "year": 2023,
            "engine_volume_cm3": 2000,
            "power_hp": 200,
            "fuel_type": "petrol",
            "transmission": "automatic",
            "photos": ["a", "b", "c", "d"],
            "equipment": ["a", "b", "c"],
        }
    )
    filters = CarSearchFilters(brand="Audi", model="A8", max_mileage_km=10000, color="black")
    assert score_listing(listing, filters) == Decimal(0)
    assert (
        score_listing(
            listing.model_copy(update={"year": 2005}),
            filters.model_copy(update={"year_from": 2022}),
        )
        is None
    )
    assert score_listing(listing.model_copy(update={"engine_volume_cm3": None}), filters) == 0
    assert score_listing(listing.model_copy(update={"photos": ["a"]}), filters) == 0
    assert listing_vat(listing) == VatStatus.INCLUDED
    assert (
        listing_vat(listing.model_copy(update={"description_original": "НДС не указан"}))
        == VatStatus.UNKNOWN
    )
    assert score_listing(listing.model_copy(update={"mileage_km": 10001}), filters) is None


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


def test_modification_must_be_present_in_listing() -> None:
    listing = candidate(1, 2000000, 0, VatStatus.UNKNOWN).listing.model_copy(
        update={"brand": "BMW", "model": "X6", "title": "BMW X6 40d"}
    )
    filters = CarSearchFilters(brand="BMW", model="X6", modification="40d")
    assert score_listing(listing, filters) is not None
    assert score_listing(listing.model_copy(update={"title": "BMW X6 30d"}), filters) is None


@pytest.mark.parametrize(
    ("modification", "badge"),
    [
        ("FSI", "Audi Q3 45 TFSI quattro S tronic"),
        ("45 FSI quattro", "45 TFSI quattro"),
        ("2,0 FSI quattro S tronic", "2.0 TFSI"),
        ("FSI 2.0 quattro S tronic", "2.0 45 TFSI S tronic quattro Fashion"),
    ],
)
async def test_q3_missing_t_requires_confirmed_specs(modification: str, badge: str) -> None:
    """Допускает пропущенную T лишь при совпадении версии, включая точную мощность."""
    filters = CarSearchFilters(
        brand="Audi",
        model="Q3",
        modification=modification,
        year_from=2026,
        nominal_engine_volume_cm3=2000,
        power_hp=Decimal(220),
        drive="full",
        transmission="robot",
    )
    listing = CarListing(
        source="auto_ru",
        external_id="123",
        brand="Audi",
        model="Q3",
        year=2026,
        price=Decimal(5_000_000),
        country="RU",
        currency="RUB",
        engine_volume_cm3=1984,
        power_hp=Decimal(220),
        fuel_type="petrol",
        transmission="робот",
        extra={"attributes": {"Привод": "полный", "Модификация": badge}},
    )
    catalog = AsyncMock()
    decision = ModificationDecision(
        index=0,
        verdict="typo",
        badge=badge,
        catalog_fuels=["petrol"],
        drive_quote="quattro",
        transmission_quote="S tronic",
        source="https://catalog.example.org/45",
    )
    catalog.compare.return_value = [decision]
    review = ModificationReview(filters, catalog)
    assert matches(listing, filters)
    assert score_listing(listing, filters) is None
    assert await review.rejections([listing], filters) == [[]]
    title_only = listing.model_copy(
        update={"title": "Audi Q3 45 TFSI quattro S tronic", "extra": {}, "transmission": None},
    )
    assert matches(title_only, filters, allow_missing=True)
    catalog.compare.return_value = [decision.model_copy(update={"badge": "45 TFSI"})]
    assert await review.rejections([title_only], filters) == [[]]
    wrong_box = title_only.model_copy(update={"transmission": "manual"})
    assert (await review.rejections([wrong_box], filters))[0]
    for changed in (
        {"power_hp": 245},
        {"power_hp": None},
        {"engine_volume_cm3": 2500},
        {"transmission": "automatic"},
        {"fuel_type": "diesel"},
        {"extra": {}, "description_original": "Также предлагаем 45 TFSI quattro S tronic"},
        {"extra": {}, "title": "Audi Q3 45 TFSI"},
        {"extra": {"attributes": {"Модификация": badge, "Привод": "передний"}}},
        {"extra": {"attributes": {"Привод": "полный", "Модификация": "40 TFSI"}}},
        {"extra": {"attributes": {"Привод": "полный", "Модификация": "45 TDI"}}},
    ):
        assert (await review.rejections([listing.model_copy(update=changed)], filters))[0], changed
    catalog.compare.return_value = [decision.model_copy(update={"verdict": "different"})]
    hybrid = title_only.model_copy(update={"title": "Audi Q3 45 TFSI e quattro S tronic"})
    assert (await review.rejections([hybrid], filters))[0]
    for changed in (
        {"power_hp": None},
        {"modification": "45 FSI Sport"},
    ):
        request = filters.model_copy(update=changed)
        assert (await ModificationReview(request, catalog).rejections([listing], request))[0]
    catalog.compare.return_value = [decision]
    for changed in (
        {"modification": "40 FSI"},
        {"search_request": "Нужна Audi Q3 без TFSI"},
        {"search_request": "Только FSI, без турбины"},
    ):
        request = filters.model_copy(update=changed)
        assert (await ModificationReview(request, catalog).rejections([listing], request))[0]
    other = listing.model_copy(update={"model": "Q5"})
    assert (await review.rejections([other], filters))[0]
    previous = listing.model_copy(update={"year": 2025, "mileage_km": 8792})
    _, same_year, low_mileage, expanded = offer_search_attempts(filters)
    assert "year_from" in (await review.rejections([previous], same_year))[0]
    assert "max_mileage_km" in (await review.rejections([previous], low_mileage))[0]
    assert await review.rejections([previous], expanded) == [[]]
    assert "year_from" in (await review.rejections([previous], same_year))[0]
    assert "year_to" in (await review.rejections([listing], expanded))[0]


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


def test_russian_automatic_transmission_matches_listing() -> None:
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


def test_vat_for_full_vat_price_in_both_offer_workflows():
    listing = candidate(1, 5_800_000, 0, VatStatus.UNKNOWN).listing
    assert (
        listing_vat(
            listing.model_copy(
                update={
                    "description_original": "Новый автомобиль, ЦЕНА УКАЗАНА С ПОЛНЫМ НДС, доставка обсуждается."
                }
            )
        )
        == VatStatus.INCLUDED
    )
    assert (
        listing_vat(
            listing.model_copy(update={"description_original": "Возможна цена с полным НДС."})
        )
        == VatStatus.UNKNOWN
    )
    assert (
        listing_vat(
            listing.model_copy(
                update={
                    "description_original": "Цена указана с полным НДС, цена без НДС по запросу."
                }
            )
        )
        == VatStatus.UNKNOWN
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
