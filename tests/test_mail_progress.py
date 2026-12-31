import asyncio
import os
from decimal import Decimal
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from app.api.schemas.mail import MailHistoryItem, MailHistoryResponse
from app.core.config import Settings
from app.domain.markup import Markup
from app.domain.schemas import CarListing, CarSearchFilters
from app.infra.models import MailCursor, MailMessage
from app.mail.history import history
from app.mail.store import MailStore
from app.offers.contracts import PreparedOffer
from app.offers.progress import OfferStage, ProviderProgress, ProviderSearchStatus
from app.providers.base import (
    ProviderAccessRestricted,
    ProviderRequestRejected,
    ProviderUnavailable,
)
from app.services.mailbox import IncomingMail
from app.services.offer_workflow import prepare_offer
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

DB = os.getenv("TEST_MAIL_DATABASE_URL")


@pytest.mark.asyncio
@pytest.mark.usefixtures("offline_engine_catalog")
@pytest.mark.parametrize(
    ("failure", "selected", "drom_calls"),
    [
        (TimeoutError(), None, 3),
        (ProviderUnavailable(), "auto_ru", 2),
        (httpx.ReadTimeout("timeout"), "drom", 2),
        (httpx.ConnectError("unavailable"), "drom", 2),
        (ProviderAccessRestricted(), "auto_ru", 1),
        (ProviderRequestRejected("404", status_code=404), "auto_ru", 1),
    ],
)
async def test_parallel_provider_search_reports_each_completion(
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
    selected: str | None,
    drom_calls: int,
) -> None:
    """Сохраняет выдачу Авто.ру и учитывает более дешёвый Дром при успешном повторе."""
    auto_done = asyncio.Event()
    drom_started = asyncio.Event()
    progress: list[tuple[OfferStage, ProviderProgress | None]] = []

    async def report(stage: OfferStage, providers: ProviderProgress | None) -> None:
        """Разрешает Дрому завершиться после записи прогресса Авто.ру."""
        progress.append((stage, providers))
        if providers and providers["auto_ru"] == ProviderSearchStatus.DONE:
            auto_done.set()

    filters = CarSearchFilters(
        brand="Porsche",
        model="Panamera",
        year_to=2026,
        max_mileage_km=1000,
        search_recent_days=30,
    )
    auto = CarListing(
        source="auto_ru",
        source_url="https://example.com/auto",
        external_id="1",
        brand="Porsche",
        model="Panamera",
        year=2026,
        mileage_km=10,
        price=Decimal(12_000_000),
        currency="RUB",
        country="RU",
        city="Самара",
        equipment=["Климат-контроль"],
    )
    drom = auto.model_copy(
        update={
            "source": "drom",
            "source_url": "https://example.com/drom",
            "price": Decimal(10_000_000),
            "city": "Казань",
        },
    )

    async def search_auto(query: CarSearchFilters) -> list[CarListing]:
        """Отвечает после запуска параллельного запроса."""
        await drom_started.wait()
        return [auto] if selected else []

    async def search_drom(query: CarSearchFilters) -> list[CarListing]:
        """Имитирует сбой и возможное восстановление площадки."""
        if drom_started.is_set() and selected == "drom":
            return [drom]
        drom_started.set()
        await auto_done.wait()
        raise failure

    providers = {
        "auto_ru": AsyncMock(search=AsyncMock(side_effect=search_auto)),
        "drom": AsyncMock(search=AsyncMock(side_effect=search_drom)),
    }
    providers["auto_ru"].get_listing.return_value = auto
    providers["drom"].get_listing.return_value = drom
    monkeypatch.setattr(
        "app.services.offer_workflow.extract_request",
        AsyncMock(return_value=filters),
    )
    monkeypatch.setattr("app.services.offer_workflow.asyncio.sleep", AsyncMock())
    monkeypatch.setattr(
        "app.services.offer_workflow.prepare_reviewed_photos",
        AsyncMock(return_value=[b"photo"]),
    )
    monkeypatch.setattr("app.services.offer_workflow.render_offer", Mock(return_value=b"pdf"))
    offer = await asyncio.wait_for(
        prepare_offer(
            "Текст",
            Settings(enabled_providers="auto_ru,drom"),
            Decimal(0),
            Markup(Decimal(200_000), Decimal(0)),
            report_progress=report,
            provider_factory=providers.__getitem__,
        ),
        timeout=3,
    )
    if selected is None:
        assert offer is None
    else:
        expected = drom if selected == "drom" else auto
        assert offer == PreparedOffer(b"pdf", expected.source_url)
        assert offer.vehicle == "Porsche Panamera, 2026"
        assert offer.listing_city == expected.city
        assert offer.listing_price_rub == expected.price
        assert offer.price_rub == expected.price + Decimal(200_000)
    assert providers["auto_ru"].search.await_count == 1
    assert providers["drom"].search.await_count == drom_calls
    assert progress[:5] == [
        (OfferStage.EXTRACTING_REQUEST, None),
        (OfferStage.SEARCHING, {"auto_ru": "searching", "drom": "searching"}),
        (OfferStage.SEARCHING, {"auto_ru": "done", "drom": "searching"}),
        (
            OfferStage.SEARCHING,
            {"auto_ru": "done", "drom": "done" if selected == "drom" else "failed"},
        ),
        (OfferStage.LOADING_LISTINGS, None),
    ]


@pytest.mark.asyncio
@pytest.mark.skipif(not DB, reason="Нужен выделенный PostgreSQL с применёнными миграциями")
async def test_mail_history_keeps_claim_scoped_preparation_and_search_timing() -> None:
    """Проверяет время поиска и защиту прогресса от записи устаревшим воркером."""
    assert DB is not None
    engine = create_async_engine(DB.replace("postgresql://", "postgresql+asyncpg://", 1))
    make_session = async_sessionmaker(engine, expire_on_commit=False)
    address = f"test-progress-{uuid4()}@example.org"
    message = IncomingMail(
        1,
        "client@example.org",
        "КП",
        "<progress@example.org>",
        "Текст",
        references="<earlier@example.org>",
    )

    async def view(session: AsyncSession) -> MailHistoryItem:
        """Читает актуальное состояние письма в истории заявок."""
        async with session.begin():
            page = await history(session, address, None, "UTC", 20, None)
            return MailHistoryResponse.model_validate(page).items[0]

    try:
        async with make_session() as session:
            store = MailStore(session, address)
            await store.ensure_cursor()
            await store.initialize_cursor(7, 0)
            await store.ingest(7, [message])
            stale = await store.claim_message(7)
            assert stale is not None
            await store.set_progress(
                stale, OfferStage.SEARCHING, {"auto_ru": ProviderSearchStatus.SEARCHING}
            )
            await store.recover_processing(7)
            claim = await store.claim_message(7)
            assert claim is not None
            await store.set_progress(
                stale, OfferStage.SEARCHING, {"drom": ProviderSearchStatus.SEARCHING}
            )
            current = await view(session)
            assert current.processing_stage == OfferStage.CLASSIFYING
            assert current.search_providers is None
            assert current.search_started_at is None

            await store.set_category(claim, "request")
            await store.set_progress(
                claim,
                OfferStage.SEARCHING,
                {"drom": ProviderSearchStatus.DONE},
                search_results={"drom": {"count": 0, "failure": None}},
            )
            await store.set_progress(claim, OfferStage.PREPARING_PHOTOS)
            selected = await view(session)
            assert selected.search_providers == {"drom": ProviderSearchStatus.DONE}
            assert selected.processing_started_at is not None
            assert selected.search_started_at is not None
            assert selected.search_finished_at is not None
            assert (
                selected.processing_started_at
                <= selected.search_started_at
                <= selected.search_finished_at
            )
            assert selected.processing_finished_at is None

            await store.finish_message(
                claim, "failed_or_delivery_unknown", processing_error="Ошибка PDF"
            )
            finished = await view(session)
            assert finished.search_results is not None
            assert finished.search_results["drom"].count == 0
            assert finished.search_results["drom"].failure is None
            assert finished.calculation is None
            assert finished.search_finished_at == selected.search_finished_at
            assert finished.processing_finished_at is not None
            assert finished.search_finished_at <= finished.processing_finished_at
    finally:
        async with engine.begin() as conn:
            for model in (MailMessage, MailCursor):
                await conn.execute(delete(model).where(model.mailbox == address))
        await engine.dispose()
