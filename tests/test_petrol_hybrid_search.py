"""Поиск бензинового E-Class от разбора письма до проверки подробной карточки."""

import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import httpx
import pytest
from app.llm.leasing import extract_request
from app.providers.codex_search import CodexSearchProvider
from app.providers.drom import DromProvider
from app.services.leasing_selection import score_listing

URL = "https://auto.drom.ru/moscow/mercedes-benz/e-class/849430688.html"
REQUEST = "Mercedes-Benz Е 300 или Е 350 черный на белом, бензин, новый в наличии"


def _drom_page(
    engine: str,
    *,
    detail: bool,
) -> str:
    """В выдаче виден только гибрид, тип ДВС указан в характеристиках самой машины."""
    record = {
        "@type": "Car",
        "name": "Mercedes-Benz E-Class",
        "brand": {"name": "Mercedes-Benz"},
        "model": "E-Class",
        "vehicleModelDate": "2026",
        "datePublished": datetime.now(UTC).isoformat(),
        "offers": {"@type": "Offer", "url": URL, "price": 9150000, "priceCurrency": "RUB"},
    }
    data = f'<script type="application/ld+json">{json.dumps(record)}</script>'
    if not detail:
        return f"""{data}
        <div data-ftid="bulls-list_bull">
          <a data-ftid="bull_title" href="{URL}">Mercedes-Benz E-Class, 2026</a>
          <div data-ftid="bull_subtitle">E 300 AT 4MATIC AMG Line Advanced</div>
          <div data-ftid="component_inline-bull-description">2.0 л (258 л.с.), гибрид, АКПП</div>
        </div>"""
    return f"""{data}
    <table data-ftid="bulletin-specifications">
      <tr><th data-ftid="property">Двигатель</th><td data-ftid="value">{engine}</td></tr>
      <tr><th data-ftid="property">Цвет</th><td data-ftid="value">черный</td></tr>
      <tr><th data-ftid="property">Пробег</th><td data-ftid="value">новый автомобиль</td></tr>
      <tr><th data-ftid="property">Комплектация</th><td data-ftid="value">E 300 AT</td></tr>
    </table>"""


@pytest.mark.parametrize(
    ("engine", "exclusion", "expected"),
    [
        ("бензин, 2.0 л, гибрид", "", True),
        ("бензин, 2.0 л, гибрид", ", без гибридов", False),
        ("дизель, 2.0 л, гибрид", "", False),
        ("2.0 л, гибрид", "", False),
    ],
)
async def test_petrol_request_checks_hybrid_engine_before_shortlisting(
    engine: str,
    exclusion: str,
    expected: bool,
) -> None:
    """Проверяет догрузку ДВС, явный запрет в письме и отбор для КП без смены типа машины."""
    requested: list[str] = []

    def respond(
        request: httpx.Request,
    ) -> httpx.Response:
        """Возвращает выдачу или детальную страницу с заданным типом двигателя."""
        requested.append(str(request.url))
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text=_drom_page(engine, detail=str(request.url) == URL),
        )

    client = AsyncMock()
    client.complete.return_value = json.dumps(
        {
            "brand": "Mercedes-Benz",
            "model": "E-Class",
            "fuel_type": "petrol",
            "color": "black",
            "vehicle_condition": "new",
        },
    )
    filters = await extract_request(REQUEST + exclusion, client)
    assert filters.modification == "E 300 или E 350"
    client.complete_structured.return_value = '{"status":"ok","urls":[]}'
    auto = AsyncMock()
    auto.search.return_value = []
    provider = CodexSearchProvider(
        client=client,
        auto_ru=auto,
        drom=DromProvider(transport=httpx.MockTransport(respond)),
    )
    search = filters.model_copy(
        update={
            "color": None,
            "search_colors": ["black"],
            "vehicle_condition": None,
            "search_in_stock": True,
            "search_recent_days": 14,
            "year_from": 2026,
        },
    )
    results = await provider.search(search)
    assert (URL in requested) == (not exclusion)
    assert [item.source_url for item in results] == ([URL] if expected else [])
    if expected:
        car = await provider.get_listing(results[0].external_id)
        assert car.fuel_type == "hybrid"
        assert score_listing(car, filters) is not None
        strict = filters.model_copy(update={"search_request": REQUEST + ", не гибрид"})
        assert score_listing(car, strict) is None
