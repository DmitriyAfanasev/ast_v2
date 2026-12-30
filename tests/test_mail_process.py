"""Проверка независимых почтовых процессов на одной тестовой очереди PostgreSQL."""

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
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
from app.domain.followups import SAMARA, FollowupCandidate, FollowupIssue, FollowupPolicy
from app.domain.listing_data import LISTING_IN_STOCK_FIELD
from app.domain.markup import Markup
from app.domain.offer_calculation import VatStatus, calculate_offer
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.seller_type import SellerType
from app.infra.database import create_engine
from app.infra.followup_mailbox import ImapFollowupMailbox
from app.infra.listings import DirectListingProcessor
from app.infra.mail_followups import PostgresFollowups
from app.infra.models import (
    MailCursor,
    MailFeedback,
    MailMessage,
    MailPendingOutgoing,
    MailPendingReadFlag,
    MailPendingSentCopy,
)
from app.llm.vehicle_request import MailKind
from app.mail import worker
from app.mail.followups import FollowupSender
from app.mail.history import PostgresMailHistory, history
from app.mail.offers import VehicleResult, offer_comparison
from app.mail.ports import FollowupMailbox, PreparedFollowup
from app.mail.process import deliver_once, receive_once, search_pool
from app.mail.review import ListingPick, ReviewGroup, ReviewGroups
from app.mail.store import MailStore
from app.offers.contracts import NoPreparedOffer
from app.services import offer_workflow
from app.services.mailbox import IncomingMail, Mailbox, MailSettings
from app.services.offer_diagnostics import OfferDiagnostics
from app.services.offer_workflow import PreparedOffer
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


@pytest.mark.parametrize("reply_during_check", [False, True])
async def test_followup_reservation_survives_worker_loss(
    stores: worker.StoreScope,
    reply_during_check: bool,
) -> None:
    """Два воркера учитывают ответ за время сверки и не повторяют неподтверждённую отправку."""
    now = datetime(2026, 12, 29, 17, tzinfo=SAMARA)
    request = IncomingMail(1, "buyer@example.org", "Camry", "<start@example.org>", "Toyota")
    mailbox = Mock(spec=Mailbox)
    mailbox.verified_request.return_value = mailbox.verified_sent_thread.return_value = True
    mailbox.send_prepared.side_effect = TimeoutError()
    async with stores() as store:
        policy = FollowupPolicy(store.mailbox, "control", now.date(), request.sender)
        mailbox.build_followup = Mailbox(MailSettings(store.mailbox, "fake")).build_followup
        await store.ensure_cursor()
        await store.initialize_cursor(7, 0)
        await store.ingest(7, [request])
        initial = await store.claim_message(7)
        assert initial
        await store.set_category(initial, "request")
        await store.queue_reply(initial, b"raw", "КП", b"pdf", vehicle="Toyota Camry")
        assert await store.claim_outgoing(request.message_id)
        await store.sent_outgoing(request.message_id, 1, 7, "<sent@example.org>", None)
        async with store.session.begin():
            row = await store.session.get(MailMessage, (store.mailbox, request.message_id))
            assert row
            row.sent_at = now - timedelta(hours=1)

    transport = ImapFollowupMailbox(mailbox)

    async def prepare_with_reply(
        item: FollowupCandidate,
        text: str,
    ) -> PreparedFollowup | FollowupIssue:
        """Фиксирует ответ отдельной сессией между проверкой IMAP и резервированием."""
        prepared = await transport.prepare(item, text)
        async with stores() as inbox:
            inbox.followups = policy
            reply = IncomingMail(
                2,
                request.sender,
                "Re: Camry",
                "<reply@example.org>",
                "Спасибо",
                references="<sent@example.org>",
                received_at=now,
            )
            await inbox.ingest(7, [reply])
        return prepared

    channel: FollowupMailbox = transport
    if reply_during_check:
        channel = Mock(spec=FollowupMailbox, prepare=prepare_with_reply)

    async def run_once() -> None:
        """Открывает новую сессию так же, как при перезапуске воркера."""
        async with stores() as store:
            store.followups = policy
            await FollowupSender(PostgresFollowups(store), channel).run(now)

    await asyncio.gather(run_once(), run_once())
    await run_once()
    assert mailbox.send_prepared.call_count == (0 if reply_during_check else 1)


async def test_cancel_reviewed_listing(stores: worker.StoreScope) -> None:
    """Отмена сохраняет список, а запоздалое КП не заменяет следующий выбор."""
    message = IncomingMail(1, "buyer@example.org", "КП", "<cancel@example.org>", "Toyota")
    first = "https://auto.drom.ru/toyota/camry/12345678.html"
    second = first.replace("12345678", "22345678")
    summary = (
        f"Найдено карточек: 2.\n• Toyota, Дром {first} — Цвет.\n• Toyota, Дром {second} — Год."
    )
    async with stores() as store:
        await store.ensure_cursor()
        await store.initialize_cursor(7, 0)
        await store.ingest(7, [message])
        initial = await store.claim_message(7)
        assert initial
        await store.set_category(initial, "request")
        await store.finish_message(initial, "no_offer", processing_error=summary)
        await store.select_listing(message.message_id, first)
        stale = await store.claim_message(7)
        assert stale
        await store.cancel_request(message.message_id)
        async with store.session.begin():
            item = (await history(store.session, store.mailbox, None, "UTC", 5, None))["items"][0]
            assert item["status"] == "cancelled" and item["processing_error"] == summary
        await store.select_listing(message.message_id, second)
        current = await store.claim_message(7)
        assert current and current.selected_listing_url == second
        await store.queue_reply(stale, b"old", "old", b"pdf", listing_url=first)
        assert not await store.due_outgoing()


@pytest.mark.parametrize("legacy", [True, False])
async def test_send_reviewed_listing(
    stores: worker.StoreScope,
    monkeypatch: pytest.MonkeyPatch,
    legacy: bool,
) -> None:
    """Сохраняет выбор при перезапуске и после отказа отправляет только вторую карточку."""
    message = IncomingMail(
        1, "buyer@example.org", "Нужен G 450 d 2027", "<choice@example.org>", "2027 год",
    )
    first = "https://auto.ru/cars/used/sale/mercedes/g_klasse/123456789-abcdef/"
    second = first.replace("123456789", "223456789")
    foreign = first.replace("123456789", "323456789")
    listing = CarListing(
        source="auto_ru", external_id="223456789-abcdef", source_url=second,
        brand="Mercedes-Benz", model="G-Class", year=2026, price=Decimal(21_000_000),
        currency="RUB", country="RU", equipment=["Обогрев руля"],
        photos=["https://example.com/cover.jpg"],
    )
    sold = listing.model_copy(update={
        "external_id": "123456789-abcdef", "source_url": first,
        "extra": {LISTING_IN_STOCK_FIELD: False},
    })
    diagnostics = OfferDiagnostics()
    diagnostics.observe(sold, reason=f"Другая версия. См. {foreign}")
    diagnostics.observe(listing, reason="Не подтверждён модельный год.")
    reader = DirectListingProcessor()
    monkeypatch.setattr(reader, "_load_listing", AsyncMock(side_effect=[sold, listing]))
    processing = worker.MailProcessing(
        Settings.model_construct(), OfferPricing.model_construct(), AsyncMock(),
        read_listing=reader.read_listing,
    )
    mailbox = Mock(spec=Mailbox)
    mailbox.current_validity.return_value = 7
    extract = AsyncMock(side_effect=AssertionError("Нельзя повторно разбирать письмо"))
    monkeypatch.setattr("app.mail.scenarios.process_message.mail_requests", extract)
    monkeypatch.setattr(
        offer_workflow, "prepare_reviewed_photos", AsyncMock(return_value=[b"x"]),
    )
    pdf = COMPANY_DETAILS.read_bytes()
    monkeypatch.setattr(offer_workflow, "render_offer", Mock(return_value=pdf))
    async with stores() as store:
        mailbox.build_reply = Mailbox(MailSettings(store.mailbox, "fake")).build_reply
        await store.ensure_cursor()
        await store.initialize_cursor(7, 0)
        await store.ingest(7, [message])
        initial = await store.claim_message(7)
        assert initial
        await store.set_category(initial, "request")
        await store.finish_message(
            initial, "no_offer", processing_error=diagnostics.summary(),
            review_urls=None if legacy else diagnostics.review_urls(),
            comparison=None if legacy else offer_comparison([
                VehicleResult("G 450 d", diagnostics),
            ]),
        )
        with pytest.raises(StateConflict):
            await store.select_listing(message.message_id, foreign)
        await store.select_listing(message.message_id, first)
        with pytest.raises(StateConflict):
            await store.select_listing(message.message_id, second)
        assert await store.claim_message(7)
    async with stores() as store:
        await store.recover_processing(7)
        claim = await store.claim_message(7)
        assert claim and claim.selected_listing_url == first
        await worker.process_message(store, mailbox, claim, processing)
        assert not await store.due_outgoing()
        async with store.session.begin():
            item = (await history(store.session, store.mailbox, None, "UTC", 5, None))["items"][0]
            assert item["status"] == "no_offer"
            reason = item["processing_error"] or ""
            assert "снят с продажи" in reason and second in reason
        await store.select_listing(message.message_id, second)
        claim = await store.claim_message(7)
        assert claim and claim.selected_listing_url == second
        await worker.process_message(store, mailbox, claim, processing)
        with pytest.raises(StateConflict):
            await store.select_listing(message.message_id, first)
        await deliver_once(store, mailbox)
        mailbox.send_prepared.assert_called_once()
        reply = mailbox.send_prepared.call_args.args[0]
        assert reply["To"] == message.sender and reply["In-Reply-To"] == message.message_id
        assert [part.get_content() for part in reply.iter_attachments()] == [pdf]
        extract.assert_not_awaited()
        async with store.session.begin():
            item = (await history(store.session, store.mailbox, None, "UTC", 5, None))["items"][0]
            assert item["status"] == "sent" and item["listing_url"] == second
            assert item["calculation"] and item["calculation"].total_rub > listing.price
            assert item["has_comparison"] is not legacy
            archive = PostgresMailHistory(store.session, store.mailbox)
            snapshot = await archive.comparison(message.message_id)
            if legacy:
                assert snapshot is None
                return
            assert snapshot and snapshot["found"] == 2
            rejected, chosen = snapshot["listings"]
            assert rejected["reason"] and not rejected["selected"]
            assert chosen["selected"] and chosen["url"] == second and not chosen["reason"]
            assert chosen["offer_rub"] == str(item["calculation"].total_rub)
            other = PostgresMailHistory(store.session, "other@example.org")
            assert await other.comparison(message.message_id) is None


@pytest.mark.parametrize(("both", "failed"), [(True, False), (False, False), (True, True)])
async def test_confirm_manual_prices_before_sending(
    stores: worker.StoreScope,
    monkeypatch: pytest.MonkeyPatch,
    both: bool,
    failed: bool,
) -> None:
    """Проверяет выбор по позициям, сохранение цен и отправку только подтверждённых PDF."""
    first = "https://auto.drom.ru/mercedes-benz/gle_coupe/12345678.html"
    second = "https://auto.ru/cars/used/sale/porsche/cayenne/123456789-abcdef/"
    message = IncomingMail(
        1, "buyer@example.org", "Два автомобиля", "<batch@example.org>",
        "GLE бюджет до 13 млн с НДС. Cayenne бюджет до 13 млн с НДС",
    )
    summary = (
        "GLE\nПоиск по запросу «GLE»\n\nНайдено карточек: 1.\n"
        f"• Mercedes, Дром {first} — Бюджет.\n\n"
        "Cayenne\nПоиск по запросу «Cayenne»\n\nНайдено карточек: 1.\n"
        f"• Porsche, Авто.ру {second} — Бюджет."
    )
    groups = ReviewGroups(groups=[
        ReviewGroup(name="GLE", urls=[first], budget_rub=Decimal(13_000_000)),
        ReviewGroup(name="Cayenne", urls=[second], budget_rub=Decimal(12_000_000)),
    ])
    picks = [ListingPick(position=1, url=second)]
    if both:
        picks.append(ListingPick(position=0, url=first))
    pdf = COMPANY_DETAILS.read_bytes()
    calculation = calculate_offer(
        Decimal(10_900_000), VatStatus.UNKNOWN, Decimal("0.22"), Markup(),
    )
    offers = [
        PreparedOffer(pdf + b"\n%GLE", first, "GLE", calculation=calculation),
        PreparedOffer(pdf + b"\n%Cayenne", second, "Cayenne", calculation=calculation),
    ]
    expected = offers if both else offers[1:]
    preparation = AsyncMock(
        side_effect=[offers[0], NoPreparedOffer("Снято с продажи")] if failed else expected,
    )
    monkeypatch.setattr("app.mail.scenarios.review.prepare_selected_offer", preparation)
    processing = worker.MailProcessing(
        Settings.model_construct(), OfferPricing.model_construct(), AsyncMock(),
        read_listing=AsyncMock(),
    )
    mailbox = Mock(spec=Mailbox)
    mailbox.current_validity.return_value = 7
    async with stores() as store:
        mailbox.build_reply = Mailbox(MailSettings(store.mailbox, "fake")).build_reply
        await store.ensure_cursor()
        await store.initialize_cursor(7, 0)
        await store.ingest(7, [message])
        initial = await store.claim_message(7)
        assert initial
        await store.set_category(initial, "request")
        await store.finish_message(
            initial, "no_offer", processing_error=summary, review_urls=[first, second],
            groups=None if both else groups,
        )
        with pytest.raises(StateConflict):
            await store.preview_listings(message.message_id, [ListingPick(position=0, url=second)])
        with pytest.raises(StateConflict):
            await store.preview_listings(message.message_id, [picks[0], picks[0]])
        await store.preview_listings(message.message_id, picks)
    assert await worker.process_next(stores, 7, mailbox, processing)
    async with stores() as store:
        assert not await store.due_outgoing()
        async with store.session.begin():
            page = await history(store.session, store.mailbox, None, "UTC", 5, None)
            item = MailHistoryResponse.model_validate(page).items[0]
            assert item.review_groups[1].budget_rub == (13_000_000 if both else 12_000_000)
            preview = item.manual_preview
            if failed:
                assert preview is None
                assert "Снято с продажи" in (item.processing_error or "")
                assert [g.urls for g in item.review_groups] == [[first], [second]]
                return
            assert preview and preview.prices[0].calculation.total_rub == 13_696_940
            assert [p.url for p in preview.picks] == [offer.listing_url for offer in expected]
        with pytest.raises(StateConflict):
            await store.confirm_preview(message.message_id, uuid4())
        await store.confirm_preview(message.message_id, preview.id)
        with pytest.raises(StateConflict):
            await store.confirm_preview(message.message_id, preview.id)
        assert await store.claim_message(7)
        await store.recover_processing(7)
    assert await worker.process_next(stores, 7, mailbox, processing)
    async with stores() as store:
        await deliver_once(store, mailbox)
        mailbox.send_prepared.assert_called_once()
        reply = mailbox.send_prepared.call_args.args[0]
        assert [p.get_content() for p in reply.iter_attachments()] == [o.pdf for o in expected]


async def test_multiple_offers_survive_delivery_restart(
    stores: worker.StoreScope,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Доставляет все КП из новой сессии после повторной загрузки того же входящего."""
    message = IncomingMail(
        1, "buyer@example.org", "Два КП", "<two@example.org>", "Audi Q7 и BMW X5",
    )
    filters = [
        CarSearchFilters(brand="Audi", model="Q7", city="Самара", max_mileage_km=0),
        CarSearchFilters(brand="BMW", model="X5", preferences="китайская сборка"),
    ]
    monkeypatch.setattr("app.mail.scenarios.process_message.mail_requests", AsyncMock(return_value=filters))
    pdf = COMPANY_DETAILS.read_bytes()
    monkeypatch.setattr(
        "app.mail.scenarios.search.prepare_offer", AsyncMock(return_value=PreparedOffer(pdf, None)),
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
            entry = MailHistoryResponse.model_validate(page).items[0]
            assert entry.extracted_parameters
            audi, bmw = entry.extracted_parameters
            assert audi and audi.vehicle == "Audi Q7"
            assert {p.value for p in audi.fields} == {"Самара", "до 0 км"}
            assert bmw and bmw.vehicle == "BMW X5"
            assert [p.value for p in bmw.fields] == ["китайская сборка"]
            assert not entry.search_conditions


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

    monkeypatch.setattr("app.mail.scenarios.search.prepare_offer", offer)
    monkeypatch.setattr("app.mail.scenarios.classify.classify_mail", AsyncMock(return_value=MailKind.REQUEST))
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
