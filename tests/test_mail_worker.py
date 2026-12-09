"""Regression tests for durable mail work and SMTP claim safety."""

import asyncio
import os
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import replace
from decimal import Decimal
from email.message import EmailMessage
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from app.core.config import Settings
from app.domain.schemas import CarListing
from app.infra.models import (
    MailCursor,
    MailMessage,
    MailPendingOutgoing,
    MailPendingReadFlag,
    MailPendingSentCopy,
)
from app.mail import worker
from app.mail.history import history
from app.mail.models import MailRetryResult
from app.mail.store import DELIVERY_UNKNOWN, ClaimedMail, MailStore
from app.services.mailbox import IncomingMail, Mailbox, parse_message
from app.services.offer_diagnostics import OfferDiagnostics
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

DB = os.getenv("TEST_MAIL_DATABASE_URL")
VALIDITY = 7


def incoming(uid: int, *, message_id: str | None = None, sender: str = "customer@example.org"):
    return IncomingMail(
        uid,
        sender,
        "КП на автомобиль",
        message_id or f"<mail-{uid}@example.org>",
        "Письмо",
        references="<earlier@example.org>",
    )


def test_references_with_null_cannot_poison_ingest():
    raw = (
        b"From: customer@example.org\r\nMessage-ID: <incoming@example.org>\r\n"
        b"References: <inval\x00id@example.org>\r\n\r\nMail body"
    )
    with pytest.raises(ValueError, match="null character"):
        parse_message(1, raw)


@pytest.mark.asyncio
async def test_workers_are_bounded_and_do_not_share_sessions(monkeypatch):
    remaining = deque(range(1, 6))
    active_sessions = set()
    seen = []
    peak = 0

    @asynccontextmanager
    async def open_store():
        yield Store(object(), None)

    class Store:
        mailbox = "inbox@example.org"

        def __init__(self, session, mailbox):
            self.session = session

        async def claim_message(self, validity):
            return (
                ClaimedMail(incoming(remaining.popleft()), validity, uuid4()) if remaining else None
            )

    async def process_message(store, _mailbox, claim, _processing):
        nonlocal peak
        assert store.session not in active_sessions
        active_sessions.add(store.session)
        peak = max(peak, len(active_sessions))
        await asyncio.sleep(0)
        seen.append(claim.message.uid)
        active_sessions.remove(store.session)

    async def send_queued_replies(*args):
        assert not active_sessions

    monkeypatch.setattr(worker, "process_message", process_message)
    monkeypatch.setattr(worker, "send_queued_replies", send_queued_replies)
    await worker.process_pending(Store(None, None), None, VALIDITY, None, open_store, 2)
    assert peak == 2
    assert sorted(seen) == list(range(1, 6))


@pytest.mark.asyncio
@pytest.mark.skipif(not DB, reason="Нужен выделенный PostgreSQL с применёнными миграциями")
@pytest.mark.parametrize("blocked_during_preparation", [False, True])
async def test_mail_without_offer_is_saved_and_never_queued(
    monkeypatch: pytest.MonkeyPatch,
    blocked_during_preparation: bool,
) -> None:
    """Проверяет историю, ручной повтор и блокировку ранее подготовленного пустого ответа."""
    assert DB is not None
    engine = create_async_engine(DB.replace("postgresql://", "postgresql+asyncpg://", 1))
    make_session = async_sessionmaker(engine, expire_on_commit=False)
    address = f"no-offer-{uuid4()}@example.org"
    mailbox = Mock(spec=Mailbox)
    processing = worker.MailProcessing(
        Settings(_env_file=None),
        worker.MailPricing(leasing_markup_rub=Decimal(0)),
        AsyncMock(),
    )
    listing = CarListing(
        source="auto_ru", external_id="1160908875-599c34e3", brand="Porsche",
        model="Cayenne", country="RU", currency="RUB", price=16_500_000,
        source_url="https://auto.ru/cars/used/sale/porsche/cayenne/1160908875-599c34e3/",
    )

    async def no_offer(
        *args: object,
        diagnostics: OfferDiagnostics,
        **kwargs: object,
    ) -> None:
        """Передаёт воркеру объяснение отказа по салону."""
        diagnostics.observe(listing, reason="По фотографиям салон запрещённого цвета (чёрный).")
        if blocked_during_preparation:
            raise worker.NoPreparedOffer("Не найдено объявление для КП.")

    monkeypatch.setattr(worker, "classify_mail", AsyncMock(return_value=worker.MailKind.REQUEST))
    monkeypatch.setattr(worker, "prepare_offer", no_offer)
    try:
        async with make_session() as session:
            store = MailStore(session, address)
            await store.ensure_cursor()
            await store.initialize_cursor(VALIDITY, 10)
            current, legacy = incoming(11), incoming(12)
            await store.ingest(VALIDITY, [current, legacy])
            claim = await store.claim_message(VALIDITY)
            assert claim is not None and claim.message.message_id == current.message_id
            await worker.process_message(store, mailbox, claim, processing)
            mailbox.build_reply.assert_not_called()
            assert await store.due_outgoing() == []

            old_claim = await store.claim_message(VALIDITY)
            assert old_claim is not None and old_claim.message.message_id == legacy.message_id
            await store.set_category(old_claim, "request")
            await store.queue_reply(
                old_claim, b"saved mail",
                "Подходящий автомобиль по текущей выборке объявлений не найден.\n\nИсходная заявка:",
                None,
            )
            await worker.send_queued_replies(store, mailbox)
            mailbox.send_prepared.assert_not_called()
            assert await store.due_outgoing() == []
            async with session.begin():
                page = await history(session, address, None, "UTC", 20, None)
            assert page["needs_attention"] == 2
            assert page["sent"] == 0
            items = {item["message_id"]: item for item in page["items"]}
            item = items[current.message_id]
            assert item["status"] == items[legacy.message_id]["status"] == "no_offer"
            assert item["response_text"] is None and item["outgoing_state"] is None
            reason = item["processing_error"] or ""
            assert "16 500 000 ₽" in reason and "запрещённого цвета (чёрный)" in reason
            assert listing.source_url in reason
            assert "№ 1160908875" not in reason
            assert await store.retry_failed_request(current.message_id) == MailRetryResult.QUEUED
    finally:
        async with engine.begin() as conn:
            for model in (MailPendingOutgoing, MailMessage, MailCursor):
                await conn.execute(delete(model).where(model.mailbox == address))
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.skipif(not DB, reason="Нужен выделенный PostgreSQL с применёнными миграциями")
async def test_mail_ingest_recovery_and_smtp_are_durable():
    engine = create_async_engine(DB.replace("postgresql://", "postgresql+asyncpg://", 1))
    make_session = async_sessionmaker(engine, expire_on_commit=False)
    address = f"test-{uuid4()}@example.org"

    class Mailbox:
        def __init__(self):
            self.sent = 0

        def send_prepared(self, outgoing):
            self.sent += 1
            raise OSError("Connection lost after starting the SMTP send")

    mailbox = Mailbox()

    try:
        async with make_session() as session:
            store = MailStore(session, address)
            await store.ensure_cursor()
            await store.initialize_cursor(VALIDITY, 10)
            current = incoming(11)
            await store.ingest(
                VALIDITY,
                [
                    current,
                    incoming(12, message_id=current.message_id),
                    incoming(13, sender=address),
                ],
            )
            assert await store.cursor() == (VALIDITY, 13)
            with pytest.raises(RuntimeError, match="UIDVALIDITY"):
                await store.ingest(VALIDITY + 1, [incoming(14)])
            assert await store.cursor() == (VALIDITY, 13)
            stale = await store.claim_message(VALIDITY)
            assert stale.message.received_at is not None
            assert replace(stale.message, received_at=None) == current
            assert await store.claim_message(VALIDITY) is None

        async with make_session() as session:
            store = MailStore(session, address)
            await store.recover_processing(VALIDITY)
            claim = await store.claim_message(VALIDITY)
            assert claim.message.message_id == stale.message.message_id
            assert claim.token != stale.token
            await store.finish_message(stale, "ignored_other")
            assert await store.pending_flags(VALIDITY) == []
            assert await store.due_outgoing() == []

            email = EmailMessage()
            email["Message-ID"] = "<reply@example.org>"
            email.set_content("Test reply")
            await store.queue_reply(stale, email.as_bytes(), "stale", None)
            assert await store.due_outgoing() == []
            await store.queue_reply(claim, email.as_bytes(), "fresh", None)
            await store.queue_reply(claim, email.as_bytes(), "duplicate", None)
            assert len(await store.due_outgoing()) == 1

            await worker.send_queued_replies(store, mailbox)
            await worker.send_queued_replies(store, mailbox)
            assert mailbox.sent == 1

            await store.ingest(VALIDITY, [incoming(14)])
            next_claim = await store.claim_message(VALIDITY)
            await store.queue_reply(next_claim, email.as_bytes(), "after restart", None)
            assert await store.claim_outgoing(next_claim.message.message_id) is not None

        async with make_session() as session:
            store = MailStore(session, address)
            await store.recover_sending()
            await worker.send_queued_replies(store, mailbox)
            assert mailbox.sent == 1
            assert await store.pending_flags(VALIDITY) == []
            assert await store.pending_copies() == []
            assert await store.cursor() == (VALIDITY, 14)
            async with session.begin():
                states = await session.scalars(
                    select(MailPendingOutgoing.state).where(MailPendingOutgoing.mailbox == address)
                )
                assert states.all() == ["unknown", "unknown"]
                errors = await session.scalars(
                    select(MailMessage.processing_error).where(MailMessage.mailbox == address)
                )
                assert errors.all() == [DELIVERY_UNKNOWN, DELIVERY_UNKNOWN]

            await store.ingest(VALIDITY, [incoming(15), incoming(16)])

        async def claim_message():
            async with make_session() as session:
                return await MailStore(session, address).claim_message(VALIDITY)

        first, second = await asyncio.gather(claim_message(), claim_message())
        assert {first.message.uid, second.message.uid} == {15, 16}
        assert await claim_message() is None
    finally:
        async with engine.begin() as conn:
            for model in (
                MailPendingOutgoing,
                MailPendingReadFlag,
                MailPendingSentCopy,
                MailMessage,
                MailCursor,
            ):
                await conn.execute(delete(model).where(model.mailbox == address))
        await engine.dispose()
