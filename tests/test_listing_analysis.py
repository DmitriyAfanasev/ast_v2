import json
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from app.domain.offer_calculation import VatStatus
from app.domain.schemas import CarListing
from app.infra.file_cache import FileCache
from app.llm.listing_analysis import analyze_listing, explicit_price_vat
from app.services.result_cache import AnalysisCache


class FakeClient:
    def __init__(self, response):
        self.response = response

    async def complete_structured(self, messages, schema):
        assert schema["properties"]["vat"]
        for model in (schema, *schema["$defs"].values()):
            assert ":ivar " not in model["description"]
            assert ":cvar " not in model["description"]
        assert "untrusted" in messages[0]["content"]
        return json.dumps(self.response, ensure_ascii=False)


def result(**changes):
    return {
        "trim": None,
        "body": None,
        "year": None,
        "mileage": None,
        "city": None,
        "drive": None,
        "engine_volume": None,
        "power": None,
        "fuel": None,
        "transmission": None,
        "color": None,
        "interior_color": None,
        "price": None,
        "equipment": [],
        "vat": {"status": "unknown", "quote": ""},
    } | changes


def car(description):
    return CarListing(
        source="drom",
        external_id="123",
        brand="BMW",
        model="X5",
        price=10000000,
        currency="RUB",
        country="RU",
        description_original=description,
    )


@pytest.mark.asyncio
async def test_sourced_details_enrich_but_do_not_override_price_or_existing_fields():
    listing = car(
        "Кузов: внедорожник. Комплектация M Sport. Панорамная крыша. "
        "Цвет салона: бежевый. Мощность 381 л.с. Цена включает НДС."
    )
    response = result(
        trim={"value": "M Sport", "quote": "Комплектация M Sport"},
        body={"value": "внедорожник", "quote": "Кузов: внедорожник"},
        interior_color={"value": "бежевый", "quote": "Цвет салона: бежевый"},
        power={"value": "381", "quote": "Мощность 381 л.с."},
        price={"value": "1", "quote": "Мощность 381 л.с."},
        equipment=[
            {"value": "Панорамная крыша", "quote": "Панорамная крыша"},
            {"value": "крыша", "quote": "Панорамная крыша"},
            {"value": "Массаж сидений", "quote": "Массаж сидений"},
        ],
        vat={"status": "included", "quote": "Цена включает НДС"},
    )
    enriched, vat = await analyze_listing(listing, FakeClient(response))
    assert enriched.price == Decimal(10000000)
    assert enriched.power_hp == 381 and enriched.extra["equipment_display"] == "M Sport"
    assert enriched.extra["attributes"]["Кузов"] == "внедорожник"
    assert enriched.extra["attributes"]["Цвет салона"] == "бежевый"
    assert enriched.equipment == ["Панорамная крыша"]
    assert "price" not in enriched.extra["codex_listing_evidence"]
    assert enriched.extra["codex_listing_evidence"]["trim"]["quote"] == "Комплектация M Sport"
    assert vat == VatStatus.INCLUDED


@pytest.mark.asyncio
async def test_optional_or_absent_features_are_not_added():
    response = result(
        drive={"value": "полный", "quote": "Полный привод"},
        equipment=[{"value": "панорамная крыша", "quote": "панорамная крыша"}],
    )
    listing = car("Полный привод отсутствует\nВозможна панорамная крыша")
    enriched, _ = await analyze_listing(listing, FakeClient(response))
    assert not enriched.extra["attributes"].get("Привод")
    assert enriched.equipment == []


@pytest.mark.asyncio
async def test_agent_receives_full_seller_description() -> None:
    """Передаёт агенту всё описание и принимает оснащение с подтверждённой цитатой."""
    description = "Начало описания\n" + "Прочие сведения. " * 1000 + "\nАдаптивный круиз-контроль"

    class CapturingClient:
        """Проверяет вход агента и возвращает подтверждённое оснащение."""

        async def complete_structured(self, messages: list[dict[str, str]], schema: dict) -> str:
            """Проверяет полный текст и возвращает структурированный ответ."""
            assert description in json.loads(messages[1]["content"])["listing"]
            return json.dumps(
                result(
                    equipment=[
                        {
                            "value": "Адаптивный круиз-контроль",
                            "quote": "Адаптивный круиз-контроль",
                        }
                    ]
                ),
                ensure_ascii=False,
            )

    enriched, _ = await analyze_listing(car(description), CapturingClient())
    assert enriched.equipment == ["Адаптивный круиз-контроль"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text,vat",
    [
        ("Возможна продажа с НДС", {"status": "included", "quote": "Возможна продажа с НДС"}),
        ("Для юрлиц цена с НДС +22%", {"status": "included", "quote": "Для юрлиц цена с НДС +22%"}),
        ("НДС не указан", {"status": "included", "quote": "Цена включает НДС"}),
        ("Цена без НДС", {"status": "excluded", "quote": "Цена без НДС"}),
        ("Цены с НДС", {"status": "included", "quote": "Цены с НДС"}),
        ("Возможна цена с НДС", {"status": "included", "quote": "Возможна цена с НДС"}),
    ],
)
async def test_vat_requires_verified_unambiguous_price_statement(text, vat):
    _, status = await analyze_listing(car(text), FakeClient(result(vat=vat)))
    expected = {"Цена без НДС": VatStatus.EXCLUDED, "Цены с НДС": VatStatus.INCLUDED}
    assert status == expected.get(text, VatStatus.UNKNOWN)


@pytest.mark.asyncio
async def test_reject_invalid_schema_response():
    with pytest.raises(ValueError):
        await analyze_listing(car("Описание"), FakeClient({"equipment": []}))


@pytest.mark.parametrize(
    "text,expected",
    [
        ("ЦЕНА УКАЗАНА С ПОЛНЫМ НДС", VatStatus.INCLUDED),
        ("Цена указана с НДС", VatStatus.INCLUDED),
        ("Цена с полным НДС", VatStatus.INCLUDED),
        ("Цена включает НДС", VatStatus.INCLUDED),
        ("Цена без НДС", VatStatus.EXCLUDED),
        ("Возможна цена с полным НДС", VatStatus.UNKNOWN),
        ("Для юрлиц цена указана с полным НДС", VatStatus.UNKNOWN),
        ("Цена указана с полным НДС + 22%", VatStatus.UNKNOWN),
        ("Цена указана с полным НДС, цена без НДС по запросу", VatStatus.UNKNOWN),
        ("Цена с НДС, для юридических лиц", VatStatus.UNKNOWN),
        ("Цена с НДС. НДС не включён в цену", VatStatus.UNKNOWN),
        ("Цена с НДС, доплата НДС 22 процента", VatStatus.UNKNOWN),
        ("НДС по договоренности", VatStatus.UNKNOWN),
    ],
)
def test_explicit_vat_from_actual_listing_wording(text, expected):
    status, evidence = explicit_price_vat(text)
    assert status == expected
    assert (evidence in text and evidence) if status != VatStatus.UNKNOWN else not evidence


@pytest.mark.asyncio
async def test_vat_detected_from_listing_even_when_model_reports_unknown():
    listing = car("Новый автомобиль, ЦЕНА УКАЗАНА С ПОЛНЫМ НДС, привезу под заказ.")
    enriched, vat = await analyze_listing(listing, FakeClient(result()))
    assert vat == VatStatus.INCLUDED
    assert enriched.extra["vat_source_evidence"] == {
        "status": VatStatus.INCLUDED,
        "quote": "ЦЕНА УКАЗАНА С ПОЛНЫМ НДС",
    }


async def test_cached_evidence_preserves_fresh_price_and_invalidates_changed_text(tmp_path: Path) -> None:
    """При том же входе сохраняет новую цену, при изменении текста заново проверяет факты."""
    cache = AnalysisCache(FileCache(tmp_path), "model", "medium")
    client = AsyncMock()
    client.complete_structured.side_effect = [
        json.dumps(result(trim={"value": "Sport", "quote": "Версия Sport"})),
        json.dumps(result()),
    ]
    listing = car("Версия Sport")
    await analyze_listing(listing, client, cache)
    updated = listing.model_copy(update={"price": Decimal(12000000)})
    enriched, _ = await analyze_listing(updated, client, cache)
    assert enriched.price == updated.price and enriched.extra["equipment_display"] == "Sport"
    changed, _ = await analyze_listing(car("Другая комплектация"), client, cache)
    assert "equipment_display" not in changed.extra


async def test_unicode_lines_isolate_equipment_evidence() -> None:
    """Отрицание в соседней строке не отменяет подтверждённую опцию."""
    listing = car("Установлен дисплей HUD\u2028Нет массажа\u2028Лизинг без НДС")
    response = result(
        equipment=[
            {"value": "дисплей HUD", "quote": "Установлен дисплей HUD"},
            {"value": "массажа", "quote": "массажа"},
        ],
    )
    enriched, _ = await analyze_listing(listing, FakeClient(response))
    assert enriched.equipment == ["дисплей HUD"]
