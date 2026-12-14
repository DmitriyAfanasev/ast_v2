import asyncio
import os
from decimal import Decimal
from uuid import uuid4

import pytest
from app.api.schemas.mail import MailHistoryResponse
from app.core.config import Settings
from app.domain.schemas import CarSearchFilters
from app.infra.models import MailCursor, MailMessage
from app.mail.history import history
from app.mail.store import MailStore
from app.services.leasing_workflow import OfferPreparationError, prepare_offer
from app.services.mailbox import IncomingMail
from app.services.offer_progress import OfferStage, ProviderSearchStatus
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

DB = os.getenv("TEST_MAIL_DATABASE_URL")


@pytest.mark.asyncio
@pytest.mark.usefixtures("offline_engine_catalog")
async def test_parallel_provider_search_reports_each_completion(monkeypatch):
    auto_done = asyncio.Event()
    drom_started = asyncio.Event()
    progress = []

    async def report(stage, providers):
        progress.append((stage, providers))
        if providers and providers["auto_ru"] == ProviderSearchStatus.DONE:
            auto_done.set()

    async def extract(text, client):
        return CarSearchFilters(brand="Porsche", model="Panamera")

    class Provider:
        def __init__(self, source):
            self.source = source

        async def search(self, filters):
            if self.source == "auto_ru":
                await drom_started.wait()
                return []
            drom_started.set()
            await auto_done.wait()
            raise TimeoutError

    monkeypatch.setattr("app.services.leasing_workflow.extract_request", extract)
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", Provider)
    with pytest.raises(OfferPreparationError, match="Дром.*не ответила вовремя"):
        await asyncio.wait_for(
            prepare_offer(
                "Текст",
                Settings(enabled_providers="auto_ru,drom"),
                Decimal(0),
                Decimal(0),
                report_progress=report,
            ),
            timeout=3,
        )
    assert progress == [
        (OfferStage.EXTRACTING_REQUEST, None),
        (OfferStage.SEARCHING, {"auto_ru": "searching", "drom": "searching"}),
        (OfferStage.SEARCHING, {"auto_ru": "done", "drom": "searching"}),
        (OfferStage.SEARCHING, {"auto_ru": "done", "drom": "failed"}),
    ]


@pytest.mark.asyncio
@pytest.mark.skipif(not DB, reason="Нужен выделенный PostgreSQL с применёнными миграциями")
async def test_mail_history_keeps_claim_scoped_preparation_and_search_timing():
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

    async def view(session):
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
            await store.set_progress(
                stale, OfferStage.SEARCHING, {"auto_ru": ProviderSearchStatus.SEARCHING}
            )
            await store.recover_processing(7)
            claim = await store.claim_message(7)
            await store.set_progress(
                stale, OfferStage.SEARCHING, {"drom": ProviderSearchStatus.SEARCHING}
            )
            current = await view(session)
            assert current.processing_stage == OfferStage.CLASSIFYING
            assert current.search_providers is None
            assert current.search_started_at is None

            await store.set_category(claim, "request")
            await store.set_progress(
                claim, OfferStage.SEARCHING, {"drom": ProviderSearchStatus.DONE}
            )
            await store.set_progress(claim, OfferStage.PREPARING_PHOTOS)
            selected = await view(session)
            assert selected.search_providers == {"drom": ProviderSearchStatus.DONE}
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
            assert finished.search_finished_at == selected.search_finished_at
            assert finished.search_finished_at <= finished.processing_finished_at
    finally:
        async with engine.begin() as conn:
            for model in (MailMessage, MailCursor):
                await conn.execute(delete(model).where(model.mailbox == address))
        await engine.dispose()
