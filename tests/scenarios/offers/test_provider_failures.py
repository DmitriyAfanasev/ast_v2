import json
import logging
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from app.core.config import Settings
from app.core.logging import JsonFormatter, log_context
from app.domain.schemas import CarSearchFilters
from app.offers.diagnostics.report import OfferDiagnostics
from app.offers.ports import OfferAdapters
from app.offers.search.contracts import OfferPreparationError
from app.providers.base import Provider as MarketplaceProvider
from app.providers.base import ProviderAccessRestricted, ProviderFailure, ProviderUnavailable
from app.providers.codex_search import CodexSearchError
from app.services.marketplace_search import search_marketplaces
from app.services.offer_workflow import prepare_offer
from support.offers import NO_MARKUP

pytestmark = pytest.mark.usefixtures("offline_engine_catalog")


async def test_provider_failure_logs_safe_reason_and_cause(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Диагностика сохраняет причину без текста исключения и данных письма."""

    def failing_provider(name: str) -> MarketplaceProvider:
        """Имитирует сбой источника с конфиденциальной первопричиной."""
        try:
            raise ValueError("secret from provider")
        except ValueError as exc:
            raise ProviderUnavailable(
                "произвольная ошибка адаптера",
                reason=ProviderFailure.LOAD,
            ) from exc

    diagnostics = OfferDiagnostics()
    with caplog.at_level(logging.WARNING), log_context(mail_uid=315):
        with pytest.raises(OfferPreparationError):
            await search_marketplaces(
                ["auto_ru"],
                CarSearchFilters(),
                None,
                provider_factory=failing_provider,
                diagnostics=diagnostics,
            )
        record = next(record for record in caplog.records if "exceptions=" in record.getMessage())
        formatted = JsonFormatter("mail-search").format(record)
    payload = json.loads(formatted)
    assert diagnostics.search_results() == {
        "auto_ru": {"count": None, "failure": "load_or_parse_failed"},
    }
    assert payload["mail_uid"] == 315
    assert payload["provider"] == "auto_ru"
    assert payload["outcome"] == "failed"
    assert payload["duration_ms"] >= 0
    assert payload["reason"] == "load_or_parse_failed"
    assert "reason=load_or_parse_failed" in payload["message"]
    assert "ProviderUnavailable -> ValueError" in payload["message"]
    assert "secret from provider" not in formatted


async def test_empty_search_after_timeout(caplog: pytest.LogCaptureFixture) -> None:
    """Отличает восстановление после таймаута от окончательного отказа площадки."""
    provider = AsyncMock()
    error = ProviderUnavailable("секрет")
    error.__cause__ = TimeoutError("секрет")
    provider.search.side_effect = [error, error, []]
    with caplog.at_level(logging.INFO):
        results = await search_marketplaces(
            ["auto_ru"],
            CarSearchFilters(brand="BMW", model="X3"),
            None,
            provider_factory=lambda _: provider,
        )
    assert results["auto_ru"][1] == []
    formatter = JsonFormatter("mail-search")
    events = [json.loads(formatter.format(record)) for record in caplog.records]
    retry, second, empty = [event for event in events if event.get("event") == "marketplace_search"]
    assert [retry["delay_seconds"], second["delay_seconds"]] == [1, 2]
    assert retry["outcome"] == "retry" and retry["reason"] == "timeout"
    assert empty["outcome"] == "empty" and empty["listing_count"] == 0
    assert "секрет" not in str(events)


async def test_codex_retry_preserves_timeout_in_search_history() -> None:
    """Сохраняет причину тайм-аута после объединения ошибок двух попыток."""
    provider = AsyncMock()
    errors = [CodexSearchError("Первая ошибка"), CodexSearchError("Вторая ошибка")]
    for error in errors:
        error.__cause__ = TimeoutError()
    provider.search.side_effect = errors
    diagnostics = OfferDiagnostics()
    with pytest.raises(OfferPreparationError, match="Повторная попытка"):
        await search_marketplaces(
            ["codex"],
            CarSearchFilters(brand="Haval", model="Jolion"),
            None,
            provider_factory=lambda _: provider,
            diagnostics=diagnostics,
            codex_timeout=60,
        )
    assert diagnostics.search_results()["codex"]["failure"] == "timeout"


async def test_search_does_not_repeat_http_429() -> None:
    """Останавливает поиск даже при общем типе ошибки с HTTP 429."""
    provider = AsyncMock()
    provider.search.side_effect = [ProviderUnavailable(status_code=429), []]
    with pytest.raises(OfferPreparationError):
        await search_marketplaces(
            ["avito"],
            CarSearchFilters(brand="BMW", model="X3"),
            None,
            provider_factory=lambda _: provider,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (TimeoutError("internal detail"), "не ответила вовремя"),
        (ProviderAccessRestricted("internal detail"), "площадка ограничила доступ"),
        (ProviderUnavailable("internal detail"), "ошибка поиска на площадке"),
    ],
)
async def test_provider_search_failure_has_safe_reason(adapters: OfferAdapters, failure, reason):
    async def extract(text, client):
        return CarSearchFilters(brand="Porsche", model="Panamera")

    class Provider:
        async def search(self, filters):
            raise failure

    adapters.extract = extract
    adapters.provider = lambda _: Provider()
    with pytest.raises(OfferPreparationError, match=rf"Auto.ru.*{reason}") as error:
        await prepare_offer(
            "text", Settings(enabled_providers="auto_ru"), Decimal(0), NO_MARKUP, adapters=adapters
        )
    assert "internal detail" not in str(error.value)
