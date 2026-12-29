"""Проверки разделения извлечённых параметров и фактических фильтров поиска."""

from decimal import Decimal

from app.domain.schemas import CarSearchFilters
from app.mail.search_parameters import extracted_parameters, saved_searches
from app.services.offer_diagnostics import OfferDiagnostics


def test_extraction_excludes_search_defaults_and_correspondence() -> None:
    """Снимок не подставляет год и пробег площадки и не копирует исходный текст письма."""
    request = CarSearchFilters(
        brand="BMW",
        model="X3",
        budget_rub=Decimal("7200000"),
        vat_required=True,
        drive="full",
        excluded_interior_colors=["red"],
        preferences="китайская сборка",
        search_request="Текст с адресами и подписью",
    )
    extracted = extracted_parameters(request)
    request.year_from = 2026
    request.search_max_mileage_km = 1000
    assert {row["label"]: row["value"] for row in extracted["fields"]} == {
        "Бюджет": "до 7 200 000 ₽",
        "НДС": "включён в цену",
        "Привод": "полный",
        "Исключить цвет салона": "красный",
        "Пожелания": "китайская сборка",
    }


def test_archived_search_keeps_positions_and_retries_separate() -> None:
    """Из сводки в фильтры не попадают результаты КП, цены и ссылки на объявления."""
    diagnostics = OfferDiagnostics()
    filters = CarSearchFilters(brand="BMW", model="X3", year_from=2026)
    diagnostics.record_search(filters)
    diagnostics.record_search(filters.model_copy(update={"year_from": 2025}))
    summary = (
        diagnostics.request_summary()
        + "\n• КП — BMW X3\n• Цена в КП — 9 028 000 ₽\n• https://example.org"
        + "\n• Поиск по запросу «Audi Q7»\n• География — Самара"
    )
    bmw, audi = saved_searches(summary)
    assert bmw["vehicle"] == "BMW X3"
    assert bmw["fields"][-1] == {"label": "Повторный поиск", "value": "Год выпуска — от 2025"}
    assert audi["fields"] == [{"label": "География", "value": "Самара"}]
