"""Проверки отмены почтового поиска через API, воркер и PostgreSQL."""

import asyncio
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from app.accounts.models import SessionUser
from app.accounts.ports import SessionAccounts
from app.api.main import app
from app.core.config import Settings
from app.core.security import COOKIE_NAME
from app.domain.errors import EntityNotFound, StateConflict
from app.domain.permissions import MAIL_HISTORY_READ
from app.infra.models import MailCursor, MailMessage, MailPendingOutgoing
from app.llm.vehicle_request import MailKind
from app.mail import worker
from app.mail.history import history
from app.mail.ports import MailCancellations
from app.mail.store import ClaimedMail, MailStore
from app.services.mailbox import IncomingMail, Mailbox
from app.services.offer_progress import OfferStage, ProviderSearchStatus
from fastapi import status
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

DB = os.getenv("TEST_MAIL_DATABASE_URL")
URL = "/api/mail/requests/cancel"


def incoming(uid: int) -> IncomingMail:
    """Создаёт письмо с уникальным в тестовом ящике идентификатором."""
    return IncomingMail(uid, "client@example.org", "КП", f"<{uid}@example.org>", "BMW")


async def test_cancel_api(dishka_overrides: Callable[[dict[type, object]], None]) -> None:
    """Проверяет права, источник запроса и HTTP-ответы отмены."""
    user: SessionUser = {
        "id": uuid4(),
        "email": "operator@example.org",
        "roles": [],
        "permissions": [],
    }
    accounts = Mock(get_user=AsyncMock(return_value=user))
    cancellations = Mock(spec=MailCancellations)
    dishka_overrides({SessionAccounts: accounts, MailCancellations: cancellations})
    body = {"message_id": incoming(1).message_id}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        assert (await client.post(URL, json=body)).status_code == status.HTTP_401_UNAUTHORIZED
        client.cookies.set(COOKIE_NAME, "operator")
        assert (await client.post(URL, json=body)).status_code == status.HTTP_403_FORBIDDEN
        user["permissions"].append(MAIL_HISTORY_READ)
        cross_site = await client.post(URL, json=body, headers={"origin": "https://other.example"})
        assert cross_site.status_code == status.HTTP_403_FORBIDDEN
        invalid = await client.post(URL, json={"message_id": ""})
        assert invalid.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
        cancellations.cancel_request.assert_not_awaited()

        response = await client.post(URL, json=body)
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"status": "cancelled"}
        cancellations.cancel_request.assert_awaited_once_with(body["message_id"])
        cancellations.cancel_request.side_effect = EntityNotFound("Нет заявки")
        assert (await client.post(URL, json=body)).status_code == status.HTTP_404_NOT_FOUND
        cancellations.cancel_request.side_effect = StateConflict("Слишком поздно")
        assert (await client.post(URL, json=body)).status_code == status.HTTP_409_CONFLICT


@pytest.mark.usefixtures("single_mail_request")
async def test_cancel_interrupts_search_and_worker_continues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Останавливает зависший поиск и освобождает место для следующего письма."""
    first, second = (ClaimedMail(incoming(uid), 7, uuid4()) for uid in (1, 2))
    store = Mock(spec=MailStore)
    store.claim_message.side_effect = [first, second, None]
    store.due_outgoing.return_value = []
    started = asyncio.Event()
    stopped = asyncio.Event()

    @asynccontextmanager
    async def open_store() -> AsyncIterator[MailStore]:
        """Выдаёт отдельный адаптер с общим состоянием очереди."""
        session = Mock(spec=MailStore)
        session.claim_message = store.claim_message
        session.is_cancelled = store.is_cancelled
        session.finish_message = store.finish_message
        session.queue_reply = store.queue_reply
        yield session

    async def cancelled(message_id: str) -> bool:
        """Отменяет только первое письмо во время поиска."""
        return started.is_set() and message_id == first.message.message_id

    async def search(*args: object, **kwargs: object) -> None:
        """Имитирует долгий поиск без промежуточного прогресса."""
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    store.is_cancelled.side_effect = cancelled
    monkeypatch.setattr(worker, "CANCELLATION_CHECK_SECONDS", 0.01)
    monkeypatch.setattr("app.mail.scenarios.search.prepare_offer", search)
    monkeypatch.setattr(
        "app.mail.scenarios.classify.classify_mail",
        AsyncMock(side_effect=[MailKind.REQUEST, MailKind.OTHER]),
    )
    processing = worker.MailProcessing(
        Settings(),
        worker.OfferPricing(),
        AsyncMock(),
    )
    async with asyncio.timeout(3):
        await worker.process_pending(store, Mock(spec=Mailbox), 7, processing, open_store, 1)
    assert stopped.is_set()
    store.queue_reply.assert_not_awaited()
    store.finish_message.assert_awaited_once_with(second, "ignored_other", processing_error=None)


@pytest.mark.skipif(not DB, reason="Нужен выделенный PostgreSQL с применёнными миграциями")
async def test_cancel_survives_recovery_and_rejects_late_reply() -> None:
    """Проверяет обе очередности отмены и сохранения ответа в разных сессиях."""
    assert DB is not None
    engine = create_async_engine(DB.replace("postgresql://", "postgresql+asyncpg://", 1))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    address = f"cancel-{uuid4()}@example.org"
    pending, active, ready = (incoming(uid) for uid in (1, 2, 3))
    try:
        async with sessions() as session, sessions() as api_session:
            store = MailStore(session, address)
            api = MailStore(api_session, address)
            await store.ensure_cursor()
            await store.initialize_cursor(7, 0)
            await store.ingest(7, [pending, active, ready])
            with pytest.raises(EntityNotFound):
                await MailStore(api_session, "other@example.org").cancel_request(pending.message_id)
            await api.cancel_request(pending.message_id)
            claim = await store.claim_message(7)
            assert claim and claim.message.message_id == active.message_id
            await store.set_category(claim, "request")
            await store.set_progress(
                claim,
                OfferStage.SEARCHING,
                {"drom": ProviderSearchStatus.SEARCHING},
            )
            await api.cancel_request(active.message_id)
            assert await store.is_cancelled(active.message_id)
            await store.set_progress(claim, OfferStage.PREPARING_REPLY)
            await store.queue_reply(claim, b"mail", "late", b"pdf")
            await store.finish_message(claim, "failed_or_delivery_unknown")
            assert await store.due_outgoing() == []
            await store.recover_processing(7)
            next_claim = await store.claim_message(7)
            assert next_claim and next_claim.message.message_id == ready.message_id
            assert await store.claim_message(7) is None
            await store.queue_reply(next_claim, b"mail", "ready", b"pdf")
            with pytest.raises(StateConflict):
                await api.cancel_request(ready.message_id)
            assert len(await store.due_outgoing()) == 1
            async with session.begin():
                page = await history(session, address, None, "UTC", 20, None)
            assert page["needs_attention"] == 0
            queued, stopped, removed = page["items"]
            assert queued["status"] == "queued"
            assert stopped["status"] == removed["status"] == "cancelled"
            assert removed["processing_finished_at"] is None
            assert stopped["processing_finished_at"] is not None
            assert stopped["search_finished_at"] == stopped["processing_finished_at"]
            assert stopped["search_providers"] is None
            assert stopped["processing_stage"] is None
            assert stopped["request_text"] == active.text
            assert stopped["outgoing_state"] is None
            await api.cancel_request(active.message_id)
            async with session.begin():
                assert await history(session, address, None, "UTC", 20, None) == page
    finally:
        async with engine.begin() as conn:
            for model in (MailPendingOutgoing, MailMessage, MailCursor):
                await conn.execute(delete(model).where(model.mailbox == address))
        await engine.dispose()
