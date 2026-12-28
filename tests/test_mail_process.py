"""Проверка независимых почтовых процессов на одной тестовой очереди PostgreSQL."""

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from email.message import EmailMessage
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pymupdf
import pytest
from app.api.schemas.mail import MailHistoryResponse
from app.core.config import OfferPricing, Settings
from app.documents.pdf import COMPANY_DETAILS
from app.domain.errors import StateConflict
from app.domain.markup import Markup
from app.domain.offer_calculation import VatStatus, calculate_offer
from app.domain.schemas import CarSearchFilters
from app.domain.seller_type import SellerType
from app.infra.database import create_engine
from app.infra.models import (
    MailCursor,
    MailFeedback,
    MailMessage,
    MailPendingOutgoing,
    MailPendingReadFlag,
    MailPendingSentCopy,
)
from app.mail import worker
from app.mail.history import PostgresMailHistory, history
from app.mail.process import deliver_once, receive_once, search_pool
from app.mail.store import MailStore
from app.services.leasing_workflow import PreparedOffer
from app.services.mailbox import IncomingMail, Mailbox, MailSettings
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker


@pytest.fixture
async def stores() -> AsyncIterator[worker.StoreScope]:
    """Выдаёт отдельные соединения и удаляет только записи тестового ящика."""
    url = os.getenv("TEST_MAIL_DATABASE_URL")
    if not url:
        pytest.skip("Нужен выделенный PostgreSQL с применёнными миграциями")
    address = f"pool-{uuid4()}@example.org"
    engine = create_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def open_store() -> AsyncIterator[MailStore]:
        """Открывает собственную сессию для каждого потребителя."""
        async with sessions() as session:
            yield MailStore(session, address)

    try:
        yield open_store
    finally:
        async with sessions.begin() as session:
            for model in (
                MailPendingReadFlag,
                MailPendingSentCopy,
                MailPendingOutgoing,
                MailFeedback,
                MailMessage,
                MailCursor,
            ):
                await session.execute(delete(model).where(model.mailbox == address))
        await engine.dispose()


async def test_multiple_offers_survive_delivery_restart(
    stores: worker.StoreScope,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Доставляет все КП из новой сессии после повторной загрузки того же входящего."""
    message = IncomingMail(
        1, "buyer@example.org", "Два КП", "<two@example.org>", "Audi Q7 и BMW X5",
    )
    filters = [
        CarSearchFilters(brand="Audi", model="Q7"),
        CarSearchFilters(brand="BMW", model="X5"),
    ]
    monkeypatch.setattr(worker, "mail_requests", AsyncMock(return_value=filters))
    pdf = COMPANY_DETAILS.read_bytes()
    monkeypatch.setattr(
        worker, "prepare_offer", AsyncMock(return_value=PreparedOffer(pdf, None)),
    )
    classifier = AsyncMock()
    classifier.complete.return_value = '{"kind":"request"}'
    processing = worker.MailProcessing(
        Settings.model_construct(), OfferPricing.model_construct(), classifier,
    )
    mailbox = Mock(spec=Mailbox)
    mailbox.current_validity.return_value = 7
    async with stores() as store:
        mailbox.build_reply = Mailbox(MailSettings(store.mailbox, "fake")).build_reply
        await store.ensure_cursor()
        await store.initialize_cursor(7, 0)
        await store.ingest(7, [message])
        claim = await store.claim_message(7)
        assert claim is not None
        await worker.process_message(store, mailbox, claim, processing)
    async with stores() as store:
        await store.recover_processing(7)
        await store.ingest(7, [message])
        assert await store.claim_message(7) is None
        await deliver_once(store, mailbox)
        await deliver_once(store, mailbox)
        mailbox.send_prepared.assert_called_once()
        reply = mailbox.send_prepared.call_args.args[0]
        assert [part.get_content() for part in reply.iter_attachments()] == [pdf, pdf]
        async with store.session.begin():
            saved = await PostgresMailHistory(store.session, store.mailbox).attachment(
                message.message_id,
            )
            assert saved
            with pymupdf.open(stream=saved, filetype="pdf") as document:
                assert len(document) == 2
            page = await history(store.session, store.mailbox, None, "UTC", 5, None)
            assert page["total"] == page["sent"] == 1


@pytest.mark.usefixtures("single_mail_request")
async def test_parallel_queue_and_delivery(
    stores: worker.StoreScope,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Десять подборов пересекаются, повторная загрузка 200 писем не дублирует ответы."""
    batch = [
        IncomingMail(i, "client@example.org", "Audi Q7", f"<{i}@example.org>", "Audi Q7")
        for i in range(1, 201)
    ]
    arrivals = asyncio.Barrier(10)
    sent: list[str] = []
    calculation = calculate_offer(
        Decimal("3185500.75"),
        VatStatus.UNKNOWN,
        Decimal("0.17"),
        Markup(Decimal("127000")),
    )

    async def offer(*args: object, **kwargs: object) -> PreparedOffer:
        """Требует десять одновременных заданий до подготовки каждой партии КП."""
        await arrivals.wait()
        return PreparedOffer(
            b"PDF", None, seller_type=SellerType.BUSINESS, calculation=calculation,
        )

    def send(message: EmailMessage) -> None:
        """Фиксирует цепочку доставленного ответа без отправки по сети."""
        sent.append(str(message["In-Reply-To"]))

    monkeypatch.setattr(worker, "prepare_offer", offer)
    monkeypatch.setattr(worker, "classify_mail", AsyncMock(return_value=worker.MailKind.REQUEST))
    settings = Settings.model_construct(mail_processing_concurrency=10)
    processing = worker.MailProcessing(settings, OfferPricing(), AsyncMock())
    async with stores() as store:
        mailbox = Mock(spec=Mailbox)
        mailbox.build_reply = Mailbox(MailSettings(store.mailbox, "fake")).build_reply
        mailbox.send_prepared.side_effect = send
        mailbox.read_after.side_effect = lambda uid: (7, batch[uid : uid + 50])
        await store.ensure_cursor()
        await store.initialize_cursor(7, 0)
        while not await receive_once(store, mailbox):
            pass
        await store.ingest(7, batch)
        interrupted = await store.claim_message(7)
        assert interrupted
        await store.recover_processing(7)
        pool = asyncio.create_task(search_pool(stores, 7, mailbox, processing))
        try:
            async with asyncio.timeout(45):
                while not await store.due_outgoing():
                    await asyncio.sleep(0.05)
                mailbox.current_validity.return_value = 8
                with pytest.raises(StateConflict):
                    await deliver_once(store, mailbox)
                assert not sent
                mailbox.current_validity.return_value = 7
                while len(sent) < len(batch):
                    await deliver_once(store, mailbox)
                    await asyncio.sleep(0.05)
        finally:
            pool.cancel()
            await asyncio.gather(pool, return_exceptions=True)
        await deliver_once(store, mailbox)
        assert sorted(sent) == sorted(item.message_id for item in batch)
        async with store.session.begin():
            states = await store.session.scalars(
                select(MailMessage.status).where(MailMessage.mailbox == store.mailbox),
            )
            assert states.all() == ["sent"] * len(batch)
            page = await history(store.session, store.mailbox, None, "UTC", 5, None)
            items = MailHistoryResponse.model_validate(page).items
            assert items and all(item.seller_type == SellerType.BUSINESS for item in items)
            assert all(item.calculation == calculation for item in items)
