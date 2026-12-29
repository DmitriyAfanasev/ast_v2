"""Regression tests for durable mail work and SMTP claim safety."""

import asyncio
import json
import os
import smtplib
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, date, datetime
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import getaddresses
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import uuid4

import pytest
from app.core.config import Settings
from app.domain.errors import InvalidInput, StateConflict
from app.domain.schemas import CarListing, CarSearchFilters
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
from app.mail.notifications import is_tender_digest
from app.mail.store import DELIVERY_UNKNOWN, ClaimedMail, MailStore, OutgoingMail
from app.providers.base import ProviderRequestRejected
from app.providers.codex_search import CodexSearchProvider
from app.services.leasing_workflow import PreparedOffer
from app.services.mailbox import (
    IncomingMail,
    Mailbox,
    MailSettings,
    PartialDeliveryError,
    parse_message,
)
from app.services.offer_diagnostics import OfferDiagnostics
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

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
@pytest.mark.usefixtures("single_mail_request")
async def test_offer_reaches_forwarders_and_signature_without_quoting_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Проверяет текст в истории и реальных адресатов SMTP после сериализации ответа."""
    request = EmailMessage()
    request["From"] = "Заказы <orders@example.org>"
    request["To"] = "INBOX@example.org"
    request["Subject"] = "Fwd: Поиск автомобиля"
    request["Message-ID"] = "<request@example.org>"
    request["References"] = "<earlier@example.org>"
    request.set_content(
        "-------- Пересылаемое сообщение --------\n"
        "16.12.2026, 08:59, Менеджер (12345@example.org):\n"
        "Кому: Заказы (orders@example.org);\n"
        "-------- Пересылаемое сообщение --------\n"
        "От: Коллега <sales@example.org>\n"
        "Кому: Менеджер <12345@EXAMPLE.ORG>\n"
        "Прошу помочь с поиском автомобиля.\n\nОтдел продаж\nclient@example.org\n",
    )
    claim = ClaimedMail(parse_message(1, request.as_bytes()), VALIDITY, uuid4())
    store = Mock(spec=MailStore)
    mailbox = Mailbox(MailSettings("inbox@example.org", "test"))
    processing = worker.MailProcessing(
        Settings(_env_file=None),
        worker.OfferPricing(),
        AsyncMock(),
    )
    monkeypatch.setattr(worker, "classify_mail", AsyncMock(return_value=worker.MailKind.REQUEST))
    monkeypatch.setattr(
        worker,
        "prepare_offer",
        AsyncMock(return_value=PreparedOffer(b"PDF", None)),
    )
    await worker.process_message(store, mailbox, claim, processing)

    _, raw, history_text, _ = store.queue_reply.await_args.args
    expected = "Направляем предварительное предложение во вложении."
    assert history_text.strip() == expected
    queued = BytesParser(_class=EmailMessage, policy=policy.default).parsebytes(raw)
    smtp = smtplib.SMTP()
    transport = Mock(return_value={})
    monkeypatch.setattr(smtplib, "SMTP_SSL", Mock(return_value=smtp))
    monkeypatch.setattr(smtp, "login", Mock())
    monkeypatch.setattr(smtp, "ehlo_or_helo_if_needed", Mock())
    monkeypatch.setattr(smtp, "sendmail", transport)
    mailbox.send_prepared(queued)

    _, recipients, wire = transport.call_args.args[:3]
    assert sorted(recipients) == [
        "12345@example.org",
        "client@example.org",
        "orders@example.org",
        "sales@example.org",
    ]
    delivered = BytesParser(_class=EmailMessage, policy=policy.default).parsebytes(wire)
    assert delivered["To"] == "orders@example.org"
    assert "Bcc" not in delivered and "Cc" not in delivered
    assert delivered["In-Reply-To"] == request["Message-ID"]
    assert delivered["References"] == "<earlier@example.org> <request@example.org>"
    body = delivered.get_body(preferencelist=("plain",))
    assert body is not None and body.get_content().strip() == expected
    assert [part.get_content() for part in delivered.iter_attachments()] == [b"PDF"]


@pytest.mark.parametrize("with_plain_text", [False, True])
def test_reply_includes_headers_html_links_and_attached_forward(with_plain_text: bool) -> None:
    """Учитывает адреса переписки, исключая служебные поля и посторонние вложения."""
    request = EmailMessage()
    request["From"] = "client@example.org"
    request["Reply-To"] = "manager@example.org"
    request["To"] = "inbox@example.org, Сотрудник <team@example.org>"
    request["Cc"] = "Team@example.org, other@example.org"
    request["Message-ID"] = "<id@example.org>"
    if with_plain_text:
        request.set_content("Подберите автомобиль.")
    request.add_alternative(
        '<p>Отдел <a href="mailto:sales%2Bcars@example.org?subject=skip@example.org">продаж</a></p>'
        "<p>contact@example.org</p><style>skip@example.org</style>",
        subtype="html",
    )
    forwarded = EmailMessage()
    forwarded["From"] = "forwarder@example.org"
    forwarded["Subject"] = "Запрос от office@example.org"
    forwarded.set_content(
        "Копия для author@example.org. mailto%3Aagent@example.org "
        "MAILTO%3aTeam@example.org mailto%3Aclient@example.org mailto%3Ainbox@example.org",
    )
    request.add_attachment(forwarded)
    request.add_attachment("skip@example.org", filename="contacts.txt")

    mailbox = Mailbox(MailSettings("inbox@example.org", "test"))
    reply = mailbox.build_reply(parse_message(1, request.as_bytes()), "КП", b"PDF")

    assert sorted(address for _, address in getaddresses(reply.get_all("Bcc", []))) == [
        "agent@example.org",
        "author@example.org",
        "contact@example.org",
        "forwarder@example.org",
        "manager@example.org",
        "office@example.org",
        "other@example.org",
        "sales+cars@example.org",
        "team@example.org",
    ]


def test_partial_smtp_refusal_is_not_success_or_safe_to_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Частичный отказ требует ручной проверки, чтобы не повторить уже принятую доставку."""
    mailbox = Mailbox(MailSettings("inbox@example.org", "test"))
    reply = mailbox.build_reply(replace(incoming(1), text="copy@example.org"), "КП", b"PDF")
    smtp = Mock()
    smtp.send_message.return_value = {"copy@example.org": (550, b"Unavailable")}
    monkeypatch.setattr(smtplib, "SMTP_SSL", Mock(return_value=smtp))
    with pytest.raises(PartialDeliveryError):
        mailbox.send_prepared(reply)


@pytest.mark.asyncio
async def test_workers_are_bounded_and_do_not_share_sessions(monkeypatch):
    remaining = deque(range(1, 6))
    third_started = asyncio.Event()
    sent = asyncio.Event()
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

    async def process_message(
        store,
        _mailbox,
        claim,
        _processing,
    ):
        nonlocal peak
        assert store.session not in active_sessions
        active_sessions.add(store.session)
        peak = max(peak, len(active_sessions))
        if claim.message.uid == 1:
            await third_started.wait()
            await sent.wait()
        if claim.message.uid == 3:
            third_started.set()
        await asyncio.sleep(0)
        seen.append(claim.message.uid)
        active_sessions.remove(store.session)

    async def send_queued_replies(sender, mailbox):
        assert sender.session not in active_sessions
        if 2 in seen and 1 not in seen:
            sent.set()

    monkeypatch.setattr(worker, "process_message", process_message)
    monkeypatch.setattr(worker, "send_queued_replies", send_queued_replies)
    processing = worker.MailProcessing(
        Settings(_env_file=None), worker.OfferPricing(), AsyncMock(),
    )
    async with asyncio.timeout(3):
        await worker.process_pending(Store(None, None), None, VALIDITY, processing, open_store, 2)
    assert peak == 2
    assert sorted(seen) == list(range(1, 6))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sender", "subject"),
    [
        ("noreply@hh.ru", "Код подтверждения"),
        ("No-Reply@example.org", "Your verification code: 123456"),
        ("mailer@kom-tender.ru", "Комтендер - 331 новый тендер"),
        ("mailer@kom-tender.ru", "Комтендер - 234 новых тендера"),
        ("mailer@kom-tender.ru", "Комтендер - 296 новых тендеров"),
    ],
)
async def test_notification_skips_classifier_and_reply(sender: str, subject: str) -> None:
    """Пропускает коды входа и дайджесты без служебных заголовков и доступной модели."""
    claim = ClaimedMail(replace(incoming(1, sender=sender), subject=subject), VALIDITY, uuid4())
    store = Mock(spec=MailStore)
    classifier = AsyncMock()
    processing = worker.MailProcessing(
        Settings(_env_file=None),
        worker.OfferPricing(),
        classifier,
    )

    await worker.process_message(store, Mock(spec=Mailbox), claim, processing)

    classifier.complete.assert_not_awaited()
    store.set_category.assert_awaited_once_with(claim, "other")
    store.finish_message.assert_awaited_once_with(claim, "ignored_other", processing_error=None)
    store.queue_reply.assert_not_awaited()


def test_tender_request_is_not_a_digest() -> None:
    """Сохраняет для классификации обращения по тендеру и пересылки от клиента."""
    assert not is_tender_digest("client@example.org", "Комтендер - 234 новых тендера")
    assert not is_tender_digest("mailer@kom-tender.ru", "Комтендер — прошу найти BMW X5")


@pytest.mark.asyncio
@pytest.mark.skipif(not DB, reason="Нужен выделенный PostgreSQL с применёнными миграциями")
async def test_history_excludes_login_codes_before_pagination_and_counts() -> None:
    """Проверяет историю с новыми уведомлениями, старыми ошибками и обычными заявками."""
    assert DB is not None
    engine = create_async_engine(DB.replace("postgresql://", "postgresql+asyncpg://", 1))
    address = f"history-{uuid4()}@example.org"
    records = [
        ("noreply@hh.ru", "Код подтверждения", None, "pending_processing"),
        ("noreply@hh.ru", "Код подтверждения", None, "failed_or_delivery_unknown"),
        (
            "No-Reply@example.org",
            "Your verification code: 123456",
            "uncertain",
            "classification_uncertain",
        ),
        ("noreply@dealer.example", "Заявка на автомобиль", "request", "failed_or_delivery_unknown"),
        ("client@example.org", "Код подтверждения", "uncertain", "classification_uncertain"),
        (None, None, None, "processing"),
    ]
    try:
        async with async_sessionmaker(engine)() as session, session.begin():
            for uid, (sender, subject, category, status) in enumerate(records, start=1):
                session.add(
                    MailMessage(
                        mailbox=address,
                        message_id=str(uid),
                        uid=uid,
                        received_at=datetime(2026, 1, 1, tzinfo=UTC) if uid in (4, 5) else None,
                        sender=sender,
                        subject=subject,
                        category=category,
                        status=status,
                    ),
                )
            first = await history(session, address, None, "UTC", 2, None)
            assert [item["uid"] for item in first["items"]] == [5, 4]
            assert (first["total"], first["requests"], first["needs_attention"]) == (3, 1, 2)
            assert first["next_cursor"] == "4"
            second = await history(session, address, None, "UTC", 2, first["next_cursor"])
            assert [item["uid"] for item in second["items"]] == [6]
            assert second["next_cursor"] is None
            day = datetime(2026, 1, 1, tzinfo=UTC).date()
            dated = await history(session, address, day, "UTC", 1, None)
            assert dated["total"] == 2 and dated["next_cursor"] == "5"
            last = await history(session, address, day, "UTC", 1, dated["next_cursor"])
            assert [item["uid"] for item in last["items"]] == [4]
            assert last["next_cursor"] is None
            empty = await history(session, address, day, "UTC", 1, "4")
            assert not empty["items"] and empty["total"] == 2
            await session.rollback()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.usefixtures("offline_engine_catalog")
@pytest.mark.parametrize(
    ("timeout_first", "quoted"),
    [(False, False), (True, False), (False, True)],
)
async def test_mail_search_uses_subject_and_body(
    monkeypatch: pytest.MonkeyPatch,
    timeout_first: bool,
    quoted: bool,
) -> None:
    """Проверяет запуск поиска, когда марка и модель указаны в теме письма."""
    message = replace(
        incoming(11),
        subject="поиск Aston Martin DBX",
        text=(
            "> Добрый день! > Ищу новый или с небольшим пробегом. > Чёрный,\r\nс НДС.\r\n"
            if quoted else "Добрый день!\n\nНовый или небольшой пробег. НДС."
        ),
        references="",
    )
    claim = ClaimedMail(message, VALIDITY, uuid4())
    classifier = AsyncMock()
    answer = '{"kind": "request"}'
    classifier.complete.side_effect = [TimeoutError(), answer] if timeout_first else [answer]
    extractor = AsyncMock()
    extractor.complete.return_value = (
        '{"brand": "Aston Martin", "model": "DBX", "vat_required": true, '
        '"preferences": "Новый или небольшой пробег"}'
    )
    provider = Mock(search=AsyncMock(return_value=[]))
    monkeypatch.setattr(
        "app.services.leasing_workflow.leasing_client",
        lambda _, *, web_search=False: extractor,
    )
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", lambda _: provider)
    store = Mock(spec=MailStore)
    mailbox = Mock(spec=Mailbox)
    processing = worker.MailProcessing(
        Settings(_env_file=None, enabled_providers="auto_ru"),
        worker.OfferPricing(),
        classifier,
    )

    await worker.process_message(store, mailbox, claim, processing)

    extractor.complete.assert_awaited_once()
    prompt = extractor.complete.await_args.args[0][-1]["content"]
    assert message.subject in prompt
    expected = message.text.lstrip("> ").strip().replace("\r\n", "\n")
    assert json.loads(classifier.complete.await_args.args[0][-1]["content"])["body"] == expected
    assert expected in prompt
    filters: CarSearchFilters = provider.search.await_args_list[0].args[0]
    assert (filters.brand, filters.model) == ("Aston Martin", "DBX")
    assert filters.vat_required
    assert filters.preferences == "Новый или небольшой пробег"
    assert filters.search_request == prompt


@pytest.mark.usefixtures("offline_engine_catalog")
async def test_latest_vehicle_replaces_quoted_offer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Длинная история не блокирует классификацию и не добавляет прежние условия в поиск."""
    question = "Есть ли Zeekr 8X Shadow в Москве, новый или БУ с небольшим пробегом?"
    message = replace(
        incoming(12),
        subject="RE: RE: RE: Fwd: RE: Zeekr 9x, 8x",
        text=(
            f"{question}\r\n\r\nFrom: Manager <manager@example.org>\r\nSent: Monday\r\n"
            "Subject: Re: Zeekr 9x, 8x\r\nНаправляем предварительное предложение во вложении.\r\n"
            "Только Хайпер, только 70 кВтч, с НДС, чёрный, от 500 л.с.\r\n" + "цитата " * 5000
        ),
    )
    classifier = AsyncMock()
    classifier.complete.return_value = '{"kind":"request"}'
    extractor = AsyncMock()
    extractor.complete.return_value = (
        '{"brand":"Zeekr","model":"8X","trim":"Shadow","city":"Москва"}'
    )
    provider = Mock(search=AsyncMock(return_value=[]))
    monkeypatch.setattr(
        "app.services.leasing_workflow.leasing_client",
        lambda _, *, web_search=False: extractor,
    )
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", lambda _: provider)
    processing = worker.MailProcessing(
        Settings(_env_file=None, enabled_providers="auto_ru"),
        worker.OfferPricing(),
        classifier,
    )
    await worker.process_message(
        Mock(spec=MailStore),
        Mock(spec=Mailbox),
        ClaimedMail(message, VALIDITY, uuid4()),
        processing,
    )

    assert json.loads(classifier.complete.await_args.args[0][-1]["content"])["body"] == question
    filters: CarSearchFilters = provider.search.await_args_list[0].args[0]
    assert (filters.model, filters.trim, filters.city) == ("8X", "Shadow", "Москва")
    assert not filters.vat_required and filters.color is None and filters.power_hp is None
    assert filters.search_request == extractor.complete.await_args.args[0][-1]["content"]
    assert filters.search_request.endswith(question)


async def test_reply_headers_prevent_search_from_old_quote() -> None:
    """Не запускает поиск из истории ответа даже при удалённом префиксе Re в теме."""
    message = replace(incoming(11), subject="Камри", text="> Ищу новую Камри")
    store = Mock(spec=MailStore)
    classifier = AsyncMock()
    classifier.complete.return_value = '{"kind":"request"}'
    processing = worker.MailProcessing(
        Settings.model_construct(), worker.OfferPricing.model_construct(), classifier,
    )
    await worker.process_message(
        store,
        Mock(spec=Mailbox),
        ClaimedMail(message, VALIDITY, uuid4()),
        processing,
    )
    assert store.finish_message.await_args.args[1] == "classification_uncertain"


async def test_classifier_deadlines_allow_manual_decision() -> None:
    """После двух тайм-аутов оператор может подтвердить заявку без автоматического ответа."""
    claim = ClaimedMail(incoming(11), VALIDITY, uuid4())
    classifier = AsyncMock()
    classifier.complete.side_effect = [TimeoutError(), TimeoutError()]
    processing = worker.MailProcessing(
        Settings(_env_file=None),
        worker.OfferPricing(),
        classifier,
    )
    store = Mock(spec=MailStore)
    await worker.process_message(store, Mock(spec=Mailbox), claim, processing)
    store.set_category.assert_awaited_once_with(claim, "uncertain")
    assert store.finish_message.await_args.args[1] == "classification_uncertain"
    store.queue_reply.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("offline_engine_catalog")
async def test_mail_stores_card_check_failures_from_both_search_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Сохраняет число найденных ссылок и конкретный сбой каждой попытки."""
    auto_url = "https://auto.ru/cars/used/sale/bmw/x5/1234567890-abcdef12/"
    drom_url = "https://auto.drom.ru/bmw/x5/12345678.html"
    auto_urls = [auto_url, auto_url.replace("abcdef12", "abcdef13")]
    client = AsyncMock()
    client.complete_structured.side_effect = [
        json.dumps({"status": "ok", "urls": urls}) for urls in (auto_urls, [drom_url])
    ]
    auto_ru = AsyncMock()
    drom = AsyncMock()

    async def stalled_card(_url: str) -> CarListing:
        """Имитирует загрузку, которая прерывается по общему времени проверки."""
        return await asyncio.Future[CarListing]()

    auto_ru.get_listing_by_url.side_effect = stalled_card
    drom.get_listing_by_url.side_effect = ProviderRequestRejected(
        "Закрытые детали запроса",
        status_code=404,
    )
    provider = CodexSearchProvider(client=client, auto_ru=auto_ru, drom=drom)
    extractor = AsyncMock()
    extractor.complete.return_value = '{"brand": "BMW", "model": "X5"}'
    monkeypatch.setattr("app.providers.codex_search._DETAIL_TIMEOUT", 0.01)
    monkeypatch.setattr(
        "app.services.leasing_workflow.leasing_client",
        lambda _, *, web_search=False: extractor,
    )
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", lambda _: provider)
    classifier = AsyncMock()
    classifier.complete.return_value = '{"kind": "request"}'
    processing = worker.MailProcessing(
        Settings(_env_file=None, enabled_providers="codex"),
        worker.OfferPricing(),
        classifier,
    )
    store = Mock(spec=MailStore)
    claim = ClaimedMail(incoming(11), VALIDITY, uuid4())

    await worker.process_message(store, Mock(spec=Mailbox), claim, processing)

    store.finish_message.assert_awaited_once()
    assert store.finish_message.await_args.args == (claim, "failed_or_delivery_unknown")
    reason: str = store.finish_message.await_args.kwargs["processing_error"]
    assert reason.splitlines() == [
        "Первая попытка. Codex нашёл ссылки для сравнения (2). "
        "Попыток открыть карточки — 2, подтверждено — 0.",
        "• Авто.ру — превышено время проверки карточки (0.01 с). Карточек — 2.",
        "Повторная попытка. Codex нашёл ссылки для сравнения (1). "
        "Попыток открыть карточки — 1, подтверждено — 0.",
        "• Дром — площадка отклонила запрос карточки (HTTP 404). Карточек — 1.",
        "Сравнить цены и подготовить КП не получилось.",
    ]
    assert "Закрытые детали запроса" not in reason
    store.queue_reply.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.skipif(not DB, reason="Нужен выделенный PostgreSQL с применёнными миграциями")
@pytest.mark.parametrize("blocked_during_preparation", [False, True])
@pytest.mark.usefixtures("single_mail_request")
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
        worker.OfferPricing(),
        AsyncMock(),
    )
    listing = CarListing(
        source="auto_ru",
        external_id="1160908875-599c34e3",
        brand="Porsche",
        model="Cayenne",
        country="RU",
        currency="RUB",
        price=16_500_000,
        source_url="https://auto.ru/cars/used/sale/porsche/cayenne/1160908875-599c34e3/",
    )

    async def no_offer(*args: object, diagnostics: OfferDiagnostics, **kwargs: object) -> None:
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
                old_claim,
                b"saved mail",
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
            current = replace(incoming(11), participants=("copy@example.org",))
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
            assert claim.message.participants == current.participants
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


@pytest.mark.parametrize("missing", [False, True])
def test_imap_batch_preserves_uid_order_and_stops_before_gap(
    monkeypatch: pytest.MonkeyPatch,
    missing: bool,
) -> None:
    """Обратный порядок ответов и пропуск UID не сдвигают курсор за недоставленное письмо."""
    client = MagicMock()
    client.select.return_value = ("OK", [])
    client.response.return_value = ("UIDVALIDITY", [b"7"])
    parts = []
    for uid in (15, 13, 11):
        if missing and uid == 13:
            continue
        raw = f"From: a@example.org\r\nMessage-ID: <{uid}@example.org>\r\n\r\n{uid}".encode()
        parts.extend([(b"1 (BODY[] {50}", raw), f" UID {uid})".encode()])
    client.uid.side_effect = [
        ("OK", [b"11 13 15"]),
        ("OK", [f"1 (UID {uid} RFC822.SIZE 50)".encode() for uid in (11, 13, 15)]),
        ("OK", parts),
    ]
    connection = MagicMock()
    connection.__enter__.return_value = client
    monkeypatch.setattr("app.services.mailbox.imaplib.IMAP4_SSL", lambda *a, **k: connection)
    generation, messages = Mailbox(MailSettings("office@example.org", "test")).read_after(10)
    assert generation == 7
    expected = [11] if missing else [11, 13, 15]
    assert [(item.uid, item.text) for item in messages] == [(uid, str(uid)) for uid in expected]


@pytest.mark.usefixtures("single_mail_request")
async def test_imap_outage_prepares_saved_request_but_defers_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Готовит КП при тайм-ауте и отправляет его только после сверки исходного ящика."""
    claim = ClaimedMail(incoming(11), VALIDITY, uuid4(), confirmed_request=True)
    store = Mock(spec=MailStore)
    store.session = AsyncMock(spec=AsyncSession)
    store.mailbox = "office@example.org"
    monkeypatch.setattr(worker, "send_feedback", AsyncMock())
    store.cursor.return_value = (VALIDITY, 11)
    store.claim_message.side_effect = [claim, None, None]
    store.pending_flags.return_value = []
    store.pending_copies.return_value = []
    mailbox = Mock(spec=Mailbox)
    mailbox.read_after.side_effect = [TimeoutError(), (VALIDITY + 1, []), (VALIDITY, [])]
    mailbox.build_reply = Mailbox(MailSettings("office@example.org", "test")).build_reply
    processing = worker.MailProcessing(
        Settings(_env_file=None), worker.OfferPricing(), AsyncMock(),
    )
    monkeypatch.setattr(
        worker, "prepare_offer", AsyncMock(return_value=PreparedOffer(b"PDF", None)),
    )

    @asynccontextmanager
    async def open_store() -> AsyncIterator[MailStore]:
        """Выдаёт очередь с одним уже принятым письмом."""
        yield store

    store.due_outgoing.side_effect = [[{"message_id": claim.message.message_id}], []]
    delay = await worker.poll_with_retry_delay(
        store, mailbox, processing, 0, 60, open_store, 1,
    )
    assert delay == (1, 30)
    assert store.queue_reply.await_args.args[3] == b"PDF"
    store.due_outgoing.assert_not_awaited()
    store.ingest.assert_not_awaited()
    with pytest.raises(StateConflict, match="UIDVALIDITY"):
        await worker.poll(store, mailbox, processing, open_store, 1)
    mailbox.send_prepared.assert_not_called()
    store.claim_outgoing.return_value = OutgoingMail(
        claim.message.message_id, 11, VALIDITY, store.queue_reply.await_args.args[1], 0, False, False,
    )
    await worker.poll(store, mailbox, processing, open_store, 1)
    mailbox.send_prepared.assert_called_once()
    store.queue_reply.assert_awaited_once()


async def test_imap_failure_during_search_keeps_active_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Сбой первого FETCH не прерывает поиск, следующий опрос и повтор флагов."""
    store = AsyncMock(spec=MailStore)
    store.session = AsyncMock(spec=AsyncSession)
    store.mailbox = "office@example.org"
    monkeypatch.setattr(worker, "send_feedback", AsyncMock())
    store.claim_message.side_effect = [ClaimedMail(incoming(1), VALIDITY, uuid4()), None]
    store.cursor.return_value = (VALIDITY, 1)
    store.due_outgoing.return_value = []
    store.pending_copies.return_value = []
    store.pending_flags.return_value = [{"uid": 1}]
    received, marked = asyncio.Event(), asyncio.Event()
    client = MagicMock()
    client.select.return_value = ("OK", [])
    client.response.return_value = ("UIDVALIDITY", [str(VALIDITY).encode()])
    client.uid.side_effect = [
        ("OK", [b"2"]), ("NO", []), ("OK", [b""]),
        *[("OK", [b""])] * 20,
    ]
    connection = MagicMock()
    connection.__enter__.return_value = client
    monkeypatch.setattr("app.services.mailbox.imaplib.IMAP4_SSL", lambda *a, **k: connection)
    mailbox = Mailbox(MailSettings("office@example.org", "test"))

    @asynccontextmanager
    async def open_store():
        """Выдаёт контролируемое хранилище без обращения к рабочему ящику."""
        yield store

    async def finish(*args: object) -> None:
        """Удерживает поиск до следующего успешного опроса и повторной отметки."""
        await received.wait()
        await marked.wait()

    async def mark(*args: object) -> bool:
        """Подтверждает повтор установки флага, пока поиск ещё занят."""
        marked.set()
        return True

    store.ingest.side_effect = lambda *args: received.set()
    monkeypatch.setattr(worker, "process_message", finish)
    monkeypatch.setattr(worker, "mark_processed_read", mark)
    settings = Settings(_env_file=None).model_copy(update={"mail_poll_interval_seconds": 0.05})
    processing = worker.MailProcessing(
        settings, worker.OfferPricing(), AsyncMock(),
    )
    async with asyncio.timeout(4):
        await worker.process_pending(store, mailbox, VALIDITY, processing, open_store, 1)
    assert received.is_set() and marked.is_set()
    assert all(call.args == (VALIDITY, []) for call in store.ingest.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("ready", [True, False])
@pytest.mark.usefixtures("single_mail_request")
async def test_search_deadline_keeps_only_prepared_offer(
    ready: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """При истечении срока ставит в очередь только уже готовое КП."""
    claim = ClaimedMail(incoming(11), VALIDITY, uuid4(), confirmed_request=True)
    processing = worker.MailProcessing(
        Settings(_env_file=None, leasing_search_timeout_seconds=1),
        worker.OfferPricing(),
        AsyncMock(),
    )
    store = Mock(spec=MailStore)

    async def stalled(*args: object, **kwargs: object) -> None:
        """Моделирует зависший поиск."""
        if ready:
            remember = kwargs["on_prepared"]
            assert callable(remember)
            remember(PreparedOffer(b"expensive", None))
            report = kwargs["report_progress"]
            assert callable(report)
            await report(worker.OfferStage.PREPARING_PHOTOS, None)
            await asyncio.sleep(1.05)
            await report(worker.OfferStage.CREATING_PDF, None)
            remember(PreparedOffer(b"PDF", None))
            await report(worker.OfferStage.LOADING_LISTINGS, None)
        await asyncio.Event().wait()

    monkeypatch.setattr(worker, "prepare_offer", stalled)
    mailbox = Mailbox(MailSettings("office@example.org", "test"))
    async with asyncio.timeout(3):
        await worker.process_message(store, mailbox, claim, processing)
    if ready:
        store.queue_reply.assert_awaited_once()
        assert store.queue_reply.await_args.args[3] == b"PDF"
        return
    assert "Превышено время" in store.finish_message.await_args.kwargs["processing_error"]
    store.queue_reply.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.skipif(not DB, reason="Нужен выделенный PostgreSQL")
async def test_history_totals_follow_commits_and_local_writes() -> None:
    """Пересчитывает итоги при фиксации другой сессии и изменении текущей транзакции."""
    assert DB is not None
    engine = create_async_engine(DB.replace("postgresql://", "postgresql+asyncpg://", 1))
    address = f"history-{uuid4()}@example.org"
    sessions = async_sessionmaker(engine)
    message = MailMessage(
        mailbox=address, message_id="a", uid=1, category="request", status="processing",
    )
    try:
        async with sessions() as writer, sessions() as reader:
            writer.add(message)
            await writer.commit()
            first = await history(reader, address, None, "UTC", 5, None)
            assert first["sent"] == 0
            assert await history(reader, address, None, "UTC", 5, None) == first
            message.status = "sent"
            await writer.commit()
            sent = await history(reader, address, None, "UTC", 5, None)
            assert sent["sent"] == 1
            own = await reader.get(MailMessage, (address, "a"))
            assert own is not None
            own.status = "processing"
            assert (await history(reader, address, None, "UTC", 5, None))["sent"] == 0
            await reader.rollback()
            await writer.delete(message)
            await writer.commit()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.skipif(not DB, reason="Нужен выделенный PostgreSQL с применёнными миграциями")
async def test_history_period_and_status() -> None:
    """Учитывает обе локальные даты, статус и смену фильтра на одном снимке."""
    assert DB is not None
    engine = create_async_engine(DB.replace("postgresql://", "postgresql+asyncpg://", 1))
    address = f"history-{uuid4()}@example.org"
    start, end = date(2026, 12, 7), date(2026, 12, 14)
    zone = "Europe/Samara"
    try:
        async with async_sessionmaker(engine)() as session:
            for uid, (day, hour, status) in enumerate([
                (6, 19, "sent"),
                (6, 20, "sent"),
                (8, 12, "failed_or_delivery_unknown"),
                (9, 12, "failed_or_delivery_unknown"),
                (14, 19, "sent"),
                (14, 20, "sent"),
            ], start=1):
                session.add(
                    MailMessage(
                        mailbox=address, message_id=str(uid), uid=uid, category="request",
                        received_at=datetime(2026, 12, day, hour, tzinfo=UTC),
                        status=status, processing_error="Таймаут" if uid == 3 else None,
                    ),
                )
            await session.commit()
            sent = await history(session, address, start, zone, 1, None, end, "sent")
            assert sent["total"] == sent["sent"] == 2
            assert sent["next_cursor"] == "5"
            last = await history(session, address, start, zone, 1, "5", end, "sent")
            assert [item["uid"] for item in last["items"]] == [2]
            errors = await history(session, address, start, zone, 5, None, end, "processing_error")
            assert errors["total"] == errors["needs_attention"] == 1
            assert [item["uid"] for item in errors["items"]] == [3]
            with pytest.raises(InvalidInput):
                await history(session, address, end, zone, 5, None, start)
    finally:
        async with engine.begin() as connection:
            await connection.execute(delete(MailMessage).where(MailMessage.mailbox == address))
        await engine.dispose()
