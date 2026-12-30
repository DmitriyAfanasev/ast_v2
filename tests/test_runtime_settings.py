"""Проверки источников и экранирования параметров окружения."""

import pytest
from app.core.config import OfferPricing, RuntimeSettings, Settings
from app.infra.database import create_engine


@pytest.mark.asyncio
async def test_postgres_credentials_survive_dsn_encoding(monkeypatch: pytest.MonkeyPatch) -> None:
    """Пароль со специальными символами доходит до SQLAlchemy без изменений."""
    monkeypatch.delenv("QUOTE_DATABASE_URL", raising=False)
    password = "test+pass @:/%#$word!&?"
    monkeypatch.setenv("QUOTE_POSTGRES_PASSWORD", password)
    monkeypatch.setenv("QUOTE_POSTGRES_USER", "test@example")
    monkeypatch.setenv("QUOTE_POSTGRES_DB", "test database")
    monkeypatch.setenv("QUOTE_POSTGRES_HOST", "::1")
    monkeypatch.setenv("QUOTE_POSTGRES_PORT", "15432")

    engine = create_engine()
    try:
        assert engine.url.password == password
        assert engine.url.username == "test@example"
        assert engine.url.database == "test database"
        assert engine.url.host == "::1"
        assert engine.url.port == 15432
    finally:
        await engine.dispose()


def test_postgres_override_and_missing_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """Явный DSN работает без пароля локальной базы, пустые значения отклоняются."""
    monkeypatch.setenv("QUOTE_POSTGRES_PASSWORD", "")
    url = "postgresql://fixture:password@external.example.test/other"
    monkeypatch.setenv("QUOTE_DATABASE_URL", url)
    assert RuntimeSettings().database_url == url

    monkeypatch.setenv("QUOTE_DATABASE_URL", "")
    with pytest.raises(RuntimeError, match="QUOTE_DATABASE_URL или QUOTE_POSTGRES_PASSWORD"):
        RuntimeSettings().database_url


def test_offer_settings_migration(monkeypatch: pytest.MonkeyPatch) -> None:
    """Старый .env сохраняет расчёт и таймаут до явного перехода на новые ключи."""
    monkeypatch.delenv("OFFER_MARKUP_MIN_RUB", raising=False)
    monkeypatch.delenv("OFFER_SEARCH_TIMEOUT_SECONDS", raising=False)
    monkeypatch.setenv("LEASING_MARKUP_MIN_RUB", "175000")
    monkeypatch.setenv("LEASING_SEARCH_TIMEOUT_SECONDS", "420")
    assert OfferPricing(_env_file=None).markup.minimum == 175000
    assert Settings(_env_file=None).offer_search_timeout_seconds == 420

    monkeypatch.setenv("OFFER_MARKUP_MIN_RUB", "200000")
    monkeypatch.setenv("OFFER_SEARCH_TIMEOUT_SECONDS", "600")
    assert OfferPricing(_env_file=None).markup.minimum == 200000
    assert Settings(_env_file=None).offer_search_timeout_seconds == 600
