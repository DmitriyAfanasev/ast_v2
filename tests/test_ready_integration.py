"""Проверки стыка каталога готовых КП с почтой, площадками и авторизацией."""

import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from app.accounts.models import SessionUser
from app.accounts.ports import SessionAccounts
from app.api.main import app
from app.core.config import Settings
from app.core.security import COOKIE_NAME
from app.domain.schemas import CarSearchFilters
from app.mail.store import MailStore
from app.mail.worker import MailPricing, MailProcessing, process_message
from app.providers.base import ProviderAccessRestricted, ProviderFailure
from app.providers.playwright_pages import VisibleAutoRuLoader
from app.providers.selenium_pages import SeleniumPageLoader
from app.ready.marketplaces import restriction
from app.ready.models import fingerprint
from app.ready.overview import Catalog
from app.services.mailbox import IncomingMail, Mailbox
from fastapi import status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

DB = os.getenv("TEST_MAIL_DATABASE_URL")


@pytest.mark.skipif(not DB, reason="Нужен выделенный PostgreSQL")
async def test_catalog_keeps_original_mail_filters_when_search_expands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Сохраняет исходную комплектацию в статистике и не переносит туда текст письма."""
    assert DB
    engine = create_async_engine(DB.replace("postgresql://", "postgresql+asyncpg://", 1))
    address = f"catalog-{uuid4()}@example.org"
    message = IncomingMail(1, "buyer@example.org", "Поиск", "abc", "Служебное примечание")
    classifier = AsyncMock()
    classifier.complete.return_value = '{"kind":"request"}'
    filters = CarSearchFilters(brand="Toyota", model="Fortuner", year_from=2026, trim="Luxury")
    monkeypatch.setattr(
        "app.services.leasing_workflow._extract_filters", AsyncMock(return_value=filters),
    )
    source = Mock(search=AsyncMock(return_value=[]))
    processing = MailProcessing(
        Settings(_env_file=None, enabled_providers="drom"),
        MailPricing(leasing_markup_rub=Decimal(0)),
        classifier,
        provider_factory=lambda _: source,
    )
    try:
        async with engine.connect() as connection:
            await connection.begin()
            async with AsyncSession(
                connection, join_transaction_mode="create_savepoint", expire_on_commit=False,
            ) as session:
                store = MailStore(session, address)
                await store.ensure_cursor()
                await store.initialize_cursor(7, 0)
                await store.ingest(7, [message])
                claim = await store.claim_message(7)
                assert claim is not None
                await process_message(store, Mock(spec=Mailbox), claim, processing)
                record = (await session.execute(
                    text("SELECT items, outcome FROM ready.demand WHERE id=:key"),
                    {"key": fingerprint(address + "\x1f" + message.message_id)},
                )).one()
                assert record.outcome == "no_offer"
                profile, = record.items
                assert (profile["model"], profile["trim"]) == ("Fortuner", "Luxury")
                assert message.text not in str(profile)
    finally:
        await engine.dispose()


async def test_catalog_honors_browser_retry_after() -> None:
    """При ограничении Авто.ру сохраняет категорию отказа и срок паузы для сборщика."""
    url = "https://auto.ru/cars/"
    context = AsyncMock()
    page = context.new_page.return_value
    page.url = url
    page.title.return_value = ""
    page.goto.return_value = Mock(status=429, headers={"retry-after": "7200"})
    guard = SeleniumPageLoader(host="auto.ru", label="Auto.ru")
    with pytest.raises(ProviderAccessRestricted) as error:
        await VisibleAutoRuLoader()._load_page(context, guard, url, set())
    now = datetime.now(UTC)
    result = restriction("auto_ru", "Москва", error.value, now)
    assert error.value.reason == ProviderFailure.HTTP
    assert result.status == "blocked" and result.pause == now + timedelta(hours=2)


async def test_catalog_read_permission_does_not_allow_collection(
    dishka_overrides: Callable[[dict[type, object]], None],
) -> None:
    """Читатель видит каталог без возможности запустить сбор за счёт компании."""
    user: SessionUser = {
        "id": uuid4(), "email": "operator@example.org", "roles": [], "permissions": [],
    }
    catalog = AsyncMock(spec=Catalog)
    catalog.current.return_value = []
    catalog.enqueue.return_value = 2
    accounts = Mock(get_user=AsyncMock(return_value=user))
    dishka_overrides({SessionAccounts: accounts, Catalog: catalog})
    url = "/api/ready-offers"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        client.cookies.set(COOKIE_NAME, "operator")
        assert (await client.get(url)).status_code == status.HTTP_403_FORBIDDEN
        user["permissions"].append("ready.offers.read")
        assert (await client.get(url)).json() == []
        assert (await client.post(url + "/run")).status_code == status.HTTP_403_FORBIDDEN
        user["roles"].append("admin")
        result = await client.post(url + "/run")
        assert result.status_code == status.HTTP_202_ACCEPTED and result.json()["queued"] == 2
