"""Регрессии предварительной браузерной справки и границ доверия."""

import base64
import json
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from app.domain.schemas import CarListing
from app.infra.file_cache import FileCache
from app.providers.browser_reference import parse_reference
from app.providers.trim_catalog import DromTrimCatalog
from app.services.reference_search import ReferenceAnswer


def test_search_snippets_are_not_presented_as_ai_answer() -> None:
    """Не называет обычные выдержки ИИ-ответом и разворачивает источник."""
    answer = parse_reference(
        '<li class="b_algo"><h2><a href="https://www.bmw.com/7-series">740d xDrive</a></h2>'
        '<p>Executive Lounge, вентиляция сидений</p></li>', "bing",
    )
    assert answer is not None
    assert answer.kind == "search_snippets"
    assert answer.sources == ("https://www.bmw.com/7-series",)
    assert "Executive Lounge" in answer.text
    assert parse_reference("<h1>Вы не робот?</h1>", "yandex") is None
    assert parse_reference("<p>Пустая выдача</p>", "bing") is None


def test_ai_answer_keeps_real_source_and_rejects_private_address() -> None:
    """Распознаёт отмеченный ИИ-блок и не включает локальные адреса в источники."""
    encoded = base64.urlsafe_b64encode(b"https://www.bmw.com/specs").decode().rstrip("=")
    answer = parse_reference(
        '<div class="b_ans">AI-generated overview: Executive Lounge '
        f'<a href="https://www.bing.com/ck/a?u=a1{encoded}">BMW</a>'
        '<a href="https://127.0.0.1/">invalid</a></div>', "bing",
    )
    assert answer is not None
    assert answer.kind == "ai_summary"
    assert answer.sources == ("https://www.bmw.com/specs",)


@pytest.mark.parametrize("invented_source", [False, True])
async def test_browser_benchmark_uses_only_retrieved_sources_and_caches_success(
    tmp_path: Path,
    invented_source: bool,
) -> None:
    """Использует быстрый разбор справки и запрещает выдуманные ссылки модели."""
    browser = AsyncMock()
    browser.search.return_value = ReferenceAnswer(
        text="740d: вентиляция сидений, проекционный дисплей",
        sources=("https://www.bmw.com/7-series",), engine="bing", kind="search_snippets",
    )
    parser = AsyncMock()
    parser.complete_structured.return_value = json.dumps({
        "name": "Верхнее оснащение", "context": "Европейский рынок",
        "features": ["Вентиляция сидений", "Проекционный дисплей"],
        "sources": ["https://invented.example/spec" if invented_source else "https://www.bmw.com/7-series"],
    })
    web_client = AsyncMock()
    listing = CarListing(
        source="drom", external_id="1", brand="BMW", model="7 серии",
        title="BMW 740d xDrive", year=2026, price=Decimal(20000000), currency="RUB", country="RU",
    )
    for _ in range(2):
        catalog = DromTrimCatalog(
            client=web_client, cache=FileCache(tmp_path), browser=browser,
            interpretation_client=parser,
        )
        result = await catalog.benchmark(listing)
        assert (result is None) == invented_source
        if result is not None:
            assert "предварительная" in result.context.lower()
            assert "выдержки поисковой выдачи" in result.context
    assert browser.search.await_count == (2 if invented_source else 1)
    web_client.complete_structured.assert_not_awaited()
