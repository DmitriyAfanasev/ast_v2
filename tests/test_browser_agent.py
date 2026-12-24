"""Проверки изоляции экспериментального поиска."""

import pytest
from app.core.config import get_settings
from app.domain.schemas import CarSearchFilters
from app.providers.avtonika import AvtonikaProvider
from app.providers.base import ProviderUnavailable
from app.providers.browser_agent import BrowserAgent, confirms_price
from app.providers.registry import get_provider
from app.services.marketplace_search import _provider_names


def test_price_requires_full_ruble_amount() -> None:
    """Часть суммы и пробег не подтверждают цену, предложенную моделью."""
    body = "15\u00a0015 000 ₽\n100 000 км"
    assert confirms_price(body, 15_015_000)
    assert not confirms_price(body, 5_015_000)
    assert not confirms_price(body, 100_000)


async def test_browser_agent_blocks_direct_search(monkeypatch: pytest.MonkeyPatch) -> None:
    """Старый список провайдеров не открывает прямой поиск при отсутствии прокси."""
    settings = get_settings()
    monkeypatch.setattr(settings, "enabled_providers", "avito,drom,auto_ru")
    monkeypatch.setattr(settings, "leasing_search_mode", "browser_agent")
    monkeypatch.setattr(settings, "auto_ru_proxy_server", "")
    assert _provider_names(settings) == ["codex", "avtonika"]
    assert isinstance(get_provider("avtonika"), AvtonikaProvider)
    for name in ("avito", "auto.ru", "drom"):
        with pytest.raises(ProviderUnavailable):
            get_provider(name)
    agent = get_provider("codex")
    assert isinstance(agent, BrowserAgent)
    with pytest.raises(ProviderUnavailable, match="прокси"):
        await agent.search(CarSearchFilters(brand="BMW"))
