"""Регрессионные проверки заявки Cayenne и подтверждения пожеланий."""

import json
from unittest.mock import AsyncMock

import pytest
from app.domain.offer_calculation import VatStatus
from app.domain.schemas import CarListing, CarSearchFilters
from app.llm.vehicle_request import extract_request
from app.offers.selection.eligibility import matches_required_evidence
from app.offers.selection.ranking import score_listing
from app.offers.selection.vat import listing_vat


def listing(**updates: object) -> CarListing:
    """Создаёт карточку с подтверждёнными поколением, цветом салона и НДС."""
    values: dict[str, object] = {
        "source": "auto_ru",
        "external_id": "123",
        "brand": "Porsche",
        "model": "Cayenne",
        "title": "Porsche Cayenne Coupe III",
        "price": 10000000,
        "currency": "RUB",
        "country": "RU",
        "year": 2025,
        "mileage_km": 5000,
        "engine_volume_cm3": 2995,
        "fuel_type": "petrol",
        "transmission": "automatic",
        "description_original": "Цена с НДС",
        "extra": {"attributes": {"Цвет салона": "бежевый"}},
    }
    values.update(updates)
    return CarListing.model_validate(values)


@pytest.mark.asyncio
async def test_extracts_interior_and_vat_requirements() -> None:
    """Извлекает исключения цветов салона и явное требование НДС."""
    client = AsyncMock()
    client.complete.return_value = json.dumps({"brand": "Porsche", "model": "Cayenne Coupe"})
    filters = await extract_request(
        "Porsche Cayenne Coupe III с НДС. Главное не черный и не красный салон",
        client,
    )
    assert filters.vat_required
    assert set(filters.excluded_interior_colors) == {"black", "red"}
    assert filters.model == "Cayenne Coupe III"


def test_cayenne_and_rounded_engine_match() -> None:
    """Принимает подтверждённые Coupe III и 2995 см³, отклоняет другую версию."""
    filters = CarSearchFilters(brand="Porsche", model="Cayenne Coupe III", engine_volume_cm3=3000)
    assert score_listing(listing(), filters) is not None
    assert (
        score_listing(listing(model="Cayenne Coupé", title="Cayenne Coupé III"), filters)
        is not None
    )
    assert score_listing(listing(engine_volume_cm3=2900), filters) is None
    assert score_listing(listing(title="Porsche Cayenne III"), filters) is None
    assert score_listing(listing(title="Porsche Cayenne Coupe II"), filters) is None


def test_missing_vat_badge_is_allowed_but_interior_needs_evidence() -> None:
    """Пропускает карточку без отметки о НДС, сохраняя проверку салона."""
    filters = CarSearchFilters(vat_required=True, excluded_interior_colors=["black", "red"])
    assert matches_required_evidence(listing(), filters) is None
    assert matches_required_evidence(listing(description_original=""), filters) is None
    assert matches_required_evidence(listing(extra={}), filters) == "interior_color_unconfirmed"
    assert (
        matches_required_evidence(
            listing(extra={"attributes": {"Цвет салона": "черный / бежевый"}}),
            filters,
        )
        == "interior_color_excluded"
    )


def test_drom_coupe_generation_refers_to_cayenne_iii() -> None:
    """Применяет нумерацию Дрома только к отдельной модели Cayenne Coupe."""
    filters = CarSearchFilters(brand="Porsche", model="Cayenne Coupe III")
    car = listing(
        source="drom",
        model="cayenne_coupe",
        title="Porsche Cayenne Coupe",
        extra={"attributes": {"Поколение": "1 поколение, рестайлинг"}},
    )
    assert score_listing(car, filters) is not None
    assert score_listing(car.model_copy(update={"model": "Cayenne"}), filters) is None
    assert score_listing(car.model_copy(update={"extra": {}}), filters) is None


@pytest.mark.parametrize(
    ("description", "expected"),
    [
        (
            "Стоимость указана с НДС. Цена актуальна при любом варианте покупки.\n"
            "Трейд-ин для юр.лиц и ИП.",
            VatStatus.INCLUDED,
        ),
        ("Цена с НДС, для юридических лиц.", VatStatus.UNKNOWN),
        (
            "Цена указана с НДС. Стоимость в объявлении сформирована при покупке в лизинг.",
            VatStatus.UNKNOWN,
        ),
        ("Цена с НДС и без НДС.", VatStatus.UNKNOWN),
        ("Продажа от юридического лица с полным НДС 22%", VatStatus.UNKNOWN),
        ("Porsche Cayenne | В том числе НДС по ставке 22%", VatStatus.INCLUDED),
        (
            "Porsche Cayenne | В том числе НДС по ставке 22%\n"
            "Стоимость в объявлении сформирована при покупке в лизинг.",
            VatStatus.UNKNOWN,
        ),
        ("В наличии доступны автомобили с НДС и без", VatStatus.UNKNOWN),
    ],
)
def test_vat_distinguishes_the_advertised_sale_from_other_terms(
    description: str,
    expected: VatStatus,
) -> None:
    """Сверяет условия продажи этой машины с явной отметкой площадки."""
    car = listing(
        description_original=description,
        extra={"attributes": {"Продажа с НДС": "Возможен вычет"}},
    )
    assert listing_vat(car) == expected


def test_accepts_documented_interior_without_an_extracted_attribute() -> None:
    """Читает цвет салона из описания и отличает его от цвета кузова и оснащения."""
    car = listing(
        description_original=(
            "Цена с НДС\n"
            "Цвет кузова: чёрный\nСалон: Светло-серый Crayon\nКрасные тормозные суппорты."
        ),
        extra={"attributes": {"Продажа с НДС": "Возможен вычет"}},
    )
    filters = CarSearchFilters(vat_required=True, excluded_interior_colors=["black", "red"])
    assert matches_required_evidence(car, filters) is None
    no_interior = car.model_copy(
        update={
            "description_original": car.description_original.replace(
                "Салон: Светло-серый Crayon\n", ""
            )
        },
    )
    assert matches_required_evidence(no_interior, filters) == "interior_color_unconfirmed"


def test_two_tone_upholstery_keeps_the_excluded_color() -> None:
    """Учитывает оба цвета из описания, даже если анализ извлёк один оттенок."""
    car = listing(
        description_original="Двухцветный кожаный салон, кожа с гладкой поверхностью Black/Mojave Beige",
        extra={"attributes": {"Цвет салона": "бежевый"}},
    )
    filters = CarSearchFilters(excluded_interior_colors=["black", "red"])
    assert matches_required_evidence(car, filters) == "interior_color_excluded"
