"""Регрессии повторного использования успешных результатов после перезапуска."""

import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from app.core.config import Settings
from app.domain.photo_colors import photo_color_requirements
from app.domain.schemas import CarListing, CarSearchFilters
from app.infra.file_cache import FileCache
from app.llm.engine_lookup import lookup_engine
from app.offers.selection.ranking import score_listing
from app.services import offer_workflow as workflow
from app.services.photo_review import review_images
from app.services.result_cache import AnalysisCache, read_result, result_key


async def test_file_cache_survives_new_instance_and_expires(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Повторно читает запись с диска и отклоняет её после TTL."""
    monkeypatch.setattr("app.infra.file_cache.time", lambda: 100)
    await FileCache(tmp_path).set("private-request", b"validated-result", 10)
    assert await FileCache(tmp_path).get("private-request") == b"validated-result"
    path = next(item for item in tmp_path.iterdir() if item.name != ".cache.lock")
    if sys.platform != "win32":
        assert path.stat().st_mode & 0o777 == 0o600
    assert "private-request" not in path.name
    monkeypatch.setattr("app.infra.file_cache.time", lambda: 111)
    assert await FileCache(tmp_path).get("private-request") is None
    assert not path.exists()


async def test_retry_uses_parameters_without_saving_mail_body(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """В течение часа повторный запуск берёт параметры из кэша, а текст из письма."""
    monkeypatch.setattr("app.infra.file_cache.time", lambda: 0)
    extract = AsyncMock(return_value=CarSearchFilters(
        brand="BMW", model="7 серии", modification="740d xDrive", search_request="private-mail-body",
        nominal_engine_volume_cm3=3000, interior_colors=["white"],
        preferred_body_colors=["black"], excluded_body_colors=["red"],
    ))
    monkeypatch.setattr(workflow, "extract_request", extract)
    settings = Settings(_env_file=None)
    first = await workflow.request_extractor(settings, FileCache(tmp_path)).single("private-mail-body")
    wrong_engine = CarListing(
        brand="BMW", model="7 серии", title="BMW 7 серии 740d xDrive", engine_volume_cm3=3500,
        source="auto_ru", external_id="123456", price=1000000, currency="RUB", country="RU",
    )
    first.year_from = 2026
    monkeypatch.setattr("app.infra.file_cache.time", lambda: 3599)
    second = await workflow.request_extractor(settings, FileCache(tmp_path)).single("private-mail-body")
    assert second.modification == "740d xDrive"
    assert second.year_from is None
    assert second.nominal_displacement_bounds == (2950, 3049)
    assert score_listing(wrong_engine, second) is None
    assert photo_color_requirements(second) == photo_color_requirements(first)
    assert second.search_request == "private-mail-body"
    extract.assert_awaited_once()
    assert all(b"private-mail-body" not in path.read_bytes() for path in tmp_path.iterdir())
    await workflow.request_extractor(settings, FileCache(tmp_path)).single("changed-body")
    assert extract.await_count == 2
    monkeypatch.setattr("app.infra.file_cache.time", lambda: 3600)
    await workflow.request_extractor(settings, FileCache(tmp_path)).single("private-mail-body")
    assert extract.await_count == 3


async def test_weekly_cache_is_ignored_after_upgrade(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Повторная обработка письма игнорирует ещё действующую запись недельного кэша."""
    settings = Settings(_env_file=None)
    cache = FileCache(tmp_path)
    old_key = result_key(
        "mail-parameters-v3",
        f"{settings.codex_text_model}:{settings.codex_text_reasoning_effort}:request",
    )
    await cache.set(old_key, b'{"brand":"BMW","model":"X3"}', 7 * 24 * 60 * 60)
    extract = AsyncMock(return_value=CarSearchFilters(brand="BMW", model="X5"))
    monkeypatch.setattr(workflow, "extract_request", extract)

    result = await workflow.request_extractor(settings, cache).single("request")
    assert result.model == "X5"


async def test_extraction_failure_is_not_cached(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """После таймаута повторная попытка действительно вызывает модель заново."""
    extract = AsyncMock(side_effect=[TimeoutError(), CarSearchFilters(brand="BMW", model="X5")])
    monkeypatch.setattr(workflow, "extract_request", extract)
    settings = Settings(_env_file=None)
    with pytest.raises(TimeoutError):
        await workflow.request_extractor(settings, FileCache(tmp_path)).single("request")
    assert list(tmp_path.iterdir()) == []
    result = await workflow.request_extractor(settings, FileCache(tmp_path)).single("request")
    assert result.model == "X5"
    assert extract.await_count == 2


async def test_invalid_cached_parameters_are_recomputed(tmp_path: Path) -> None:
    """Битый JSON не прерывает обработку письма."""
    from_cache = FileCache(tmp_path)
    await from_cache.set("key", json.dumps({"year_from": "invalid"}).encode(), 60)
    assert await read_result(from_cache, "key", CarSearchFilters) is None


async def test_engine_cache_retries_failure_and_reuses_success(tmp_path: Path) -> None:
    """Таймаут справки не кэшируется, успешные характеристики переживают новый адаптер."""
    client = AsyncMock()
    client.complete_structured.side_effect = [TimeoutError(), json.dumps({
        "sources": ["https://www.bmw.com/specifications"],
        "power_hp": [286], "displacement_cm3": 2993,
        "marketplace_fuels": ["diesel"], "drive": "full", "model_year_generation": None,
    })]
    filters = CarSearchFilters(brand="BMW", model="7 серии", modification="740d xDrive")
    assert await lookup_engine(filters, client, cache=FileCache(tmp_path)) is None
    found = await lookup_engine(filters, client, cache=FileCache(tmp_path))
    assert found is not None and found.displacement_cm3 == 2993
    again = await lookup_engine(filters, client, cache=FileCache(tmp_path))
    assert again == found
    assert client.complete_structured.await_count == 2


async def test_gallery_cache_rechecks_new_bytes_and_never_skips_final_review(tmp_path: Path) -> None:
    """Повторный анализ тех же снимков не подменяет контроль ретуши."""
    cache = AnalysisCache(FileCache(tmp_path), "model", "low")
    client = AsyncMock()
    client.run.side_effect = [
        json.dumps({"photos": [{
            "index": 0, "cover": cover, "cover_certain": True, "uncertain": False, "regions": [],
        }]})
        for cover in (True, False, False)
    ]
    assert (await review_images([b"a"], client, cache=cache))[0].cover
    assert (await review_images([b"a"], client, cache=cache))[0].cover
    assert not (await review_images([b"b"], client, cache=cache))[0].cover
    assert not (await review_images([b"a"], client, cache=cache, already_masked=True))[0].cover


async def test_prune_preserves_replaced_entries_and_unrelated_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Убирает старые ключи без повторного чтения и сохраняет новые версии."""
    cache = FileCache(tmp_path)
    monkeypatch.setattr("app.infra.file_cache.time", lambda: 10)
    await cache.set("old", b"old", 2)
    await cache.set("replaced", b"old", 2)
    other = tmp_path / "note"
    other.write_bytes(b"keep")
    monkeypatch.setattr("app.infra.file_cache.time", lambda: 15)
    await cache.set("replaced", b"new", 10)
    cache.prune()
    assert len([p for p in tmp_path.iterdir() if p.name != ".cache.lock"]) == 2
    assert await cache.get("replaced") == b"new" and other.read_bytes() == b"keep"
