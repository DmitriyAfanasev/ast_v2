"""Проверки общего расписания запросов воркеров на реальной SQLite."""

import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest
from app.core.config import Settings
from app.providers.base import ProviderUnavailable
from app.providers.request_spacing import _reserve, wait_for_marketplace


async def test_workers_share_interval_per_marketplace(tmp_path: Path) -> None:
    """Из одновременных запросов к одной площадке проходит один без задержки других площадок."""
    path = tmp_path / "starts.sqlite"
    with patch("app.providers.request_spacing.time") as clock:
        clock.monotonic.return_value = 10.0
        delays = await asyncio.gather(
            asyncio.to_thread(_reserve, path, "drom", 2),
            asyncio.to_thread(_reserve, path, "drom", 2),
        )
        assert sorted(delays) == [0, 2]
        assert _reserve(path, "avito", 2) == 0
        clock.monotonic.return_value = 11.5
        assert _reserve(path, "drom", 2) == 0.5
        clock.monotonic.return_value = 12.0
        assert _reserve(path, "drom", 2) == 0


async def test_spacing_storage_error_does_not_allow_request(tmp_path: Path) -> None:
    """При недоступности базы воркер не начинает неограниченную загрузку."""
    settings = Settings(marketplace_interval_seconds=2, marketplace_spacing_db=tmp_path)
    with pytest.raises(ProviderUnavailable, match="интервал"):
        await wait_for_marketplace("auto_ru", settings)
