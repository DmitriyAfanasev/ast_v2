"""Проверки восстановления отправки КП без обращения к рабочему почтовому ящику."""

import os
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from email import policy
from email.message import EmailMessage
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import uuid4

import pytest
from app.cli.mail_followup import set_action
from app.domain.followups import SAMARA, FollowupPolicy, FollowupThread
from app.infra.followup_mailbox import ImapFollowupMailbox
from app.infra.mail_followups import PostgresFollowups
from app.infra.models import MailFeedback, MailMessage, MailPendingOutgoing, TelegramOutbox
from app.infra.telegram import TelegramBot, TelegramSubmissionUnknown, TelegramUnavailable
from app.infra.telegram_call_list import TelegramCallList
from app.mail.feedback import send_feedback
from app.mail.followup_report import followup_report
from app.mail.followups import FollowupSender
from app.mail.history import PostgresMailHistory
from app.mail.models import FollowupStatus
from app.mail.store import MailStore
from app.mail.worker import send_queued_replies
from app.services.mailbox import (
    ImapReadError,
    IncomingMail,
    Mailbox,
    MailSettings,
    PartialDeliveryError,
    RetryableSendError,
)
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

ORIGINAL = "<request@example.org>"
REPLY = "<reply@example.org>"
VALIDITY = 7
FRIDAY = datetime(2026, 12, 25, 17, tzinfo=SAMARA)
MONDAY = FRIDAY + timedelta(days=3)


@pytest.fixture
def imap(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Подменяет IMAP-соединение с системной папкой отправленных писем."""
    client = MagicMock()
    client.list.return_value = ("OK", [b'(\\Sent) "/" "Sent"'])
    client.select.return_value = ("OK", [b"1"])
    connection = MagicMock()
    connection.__enter__.return_value = client
    monkeypatch.setattr("app.services.mailbox.imaplib.IMAP4_SSL", Mock(return_value=connection))
    return client


@pytest.mark.parametrize(
    ("headers", "expected", "fallback"),
    [
        (b"Message-ID: <reply@example.org>", True, False),
        (b"Message-ID: <manual@example.org>\r\nIn-Reply-To: <request@example.org>", True, True),
        (b"Message-ID: <other@example.org>\r\nIn-Reply-To: <different@example.org>", False, True),
    ],
)
def test_sent_lookup_by_exact_headers(
    imap: MagicMock,
    headers: bytes,
    expected: bool,
    fallback: bool,
) -> None:
    """Распознаёт ручной ответ и заголовки при отказе поиска и UID после литерала."""
    mailbox = Mailbox(MailSettings("office@example.org", "test"))
    imap.uid.side_effect = [
        *([("NO", [])] if fallback else []),
        ("OK", [b"24"]),
        (
            "OK",
            [
                (b"1 (BODY[HEADER.FIELDS (MESSAGE-ID IN-REPLY-TO)]", headers + b"\r\n\r\n"),
                b" UID 24)",
            ],
        ),
    ]
    assert mailbox.has_sent_reply(REPLY, ORIGINAL) is expected
    imap.append.assert_not_called()


def test_sent_lookup_requires_complete_imap_response(imap: MagicMock) -> None:
    """Отличает пустую выдачу от пропуска SEARCH, неверного UID и пропуска FETCH."""
    mailbox = Mailbox(MailSettings("office@example.org", "test"))
    imap.uid.side_effect = [
        ("OK", [None]),
        ("OK", [b"unexpected"]),
        ("OK", [b"24"]),
        ("OK", []),
        ("OK", [b""]),
    ]
    for _ in range(3):
        with pytest.raises(ImapReadError):
            mailbox.has_sent_reply(REPLY, ORIGINAL)
    assert not mailbox.has_sent_reply(REPLY, ORIGINAL)


@pytest.fixture
async def queued() -> AsyncIterator[MailStore]:
    """Готовит письмо с КП в изолированной транзакции тестовой базы PostgreSQL."""
    url = os.getenv("TEST_MAIL_DATABASE_URL")
    if not url:
        pytest.skip("Нужен выделенный PostgreSQL с применёнными миграциями")
    engine = create_async_engine(url.replace("postgresql://", "postgresql+asyncpg://", 1))
    address = f"test-{uuid4()}@example.org"
    try:
        async with engine.connect() as conn:
            await conn.begin()
            async with AsyncSession(conn, join_transaction_mode="create_savepoint") as session:
                store = MailStore(session, address)
                await store.ensure_cursor()
                await store.initialize_cursor(VALIDITY, 0)
                request = IncomingMail(1, "to@example.org", "КП", ORIGINAL, "copy@example.org")
                await store.ingest(VALIDITY, [request])
                claim = await store.claim_message(VALIDITY)
                assert claim is not None
                mailbox = Mailbox(MailSettings(address, "test"))
                reply = mailbox.build_reply(request, "Ответ", b"pdf")
                reply.replace_header("Message-ID", REPLY)
                await store.queue_reply(claim, reply.as_bytes(policy=policy.SMTP), "Ответ", b"pdf")
                yield store
    finally:
        await engine.dispose()


@pytest.fixture
async def sent_offer(queued: MailStore) -> Mock:
    """Готовит фактически отправленное КП, подменяя только почтовый сервер."""
    queued.followups = FollowupPolicy(queued.mailbox, "control", FRIDAY.date(), "to@example.org")
    assert await queued.claim_outgoing(ORIGINAL)
    await queued.sent_outgoing(ORIGINAL, 1, VALIDITY, REPLY, None)
    async with queued.session.begin():
        await queued.session.execute(
            update(MailMessage)
            .where(MailMessage.mailbox == queued.mailbox)
            .values(
                category="request",
                offer_vehicle="Toyota Camry",
                sent_at=FRIDAY - timedelta(hours=1),
                subject="КП для copy@example.org",
            ),
        )
    mailbox = Mock(spec=Mailbox)
    mailbox.build_followup = Mailbox(MailSettings(queued.mailbox, "fake")).build_followup
    mailbox.verified_request.return_value = True
    mailbox.verified_sent_thread.return_value = True
    return mailbox


async def test_followup_history(queued: MailStore, sent_offer: Mock) -> None:
    """История применяет фильтр к заявке и счётчикам, не создавая вторую запись из ответа."""
    history = PostgresMailHistory(queued.session, queued.mailbox, queued.followups)
    async with queued.session.begin():
        waiting = await history.page(None, "UTC", 1, None, followup=FollowupStatus.WAITING)
        planned = waiting["items"][0]["followup"]
        assert planned and planned["next_at"] == FRIDAY

    sender = FollowupSender(PostgresFollowups(queued), ImapFollowupMailbox(sent_offer))
    await sender.run(FRIDAY)
    async with queued.session.begin():
        pending = await history.page(None, "UTC", 1, None, followup="unanswered")
        first = pending["items"][0]["followup"]
        assert first and first["first_at"] == FRIDAY and first["next_at"] == MONDAY.replace(hour=9)

    reply = IncomingMail(
        2,
        "to@example.org",
        "Re: КП",
        "<replacement@example.org>",
        "Не подходит, замените машину\n\nпт, 25 дек. 2026 г. в 17:00, <office@example.org>:\n> КП",
        references=str(sent_offer.send_prepared.call_args.args[0]["Message-ID"]),
        received_at=FRIDAY + timedelta(minutes=5),
    )
    await queued.ingest(VALIDITY, [reply])
    async with queued.session.begin():
        assert (await history.page(None, "UTC", 1, None, followup="unanswered"))["total"] == 0
        page = await history.page(None, "UTC", 1, None, None, "sent", FollowupStatus.ANSWERED)
        assert page["total"] == page["sent"] == 1 and page["next_cursor"] is None
        info = page["items"][0]["followup"]
        assert info and info["status"] == FollowupStatus.REPLACEMENT
        assert info["answer"] == "Не подходит, замените машину"
        assert info["next_at"] is None and info["second_at"] is None


async def test_single_followup_across_restart(queued: MailStore, sent_offer: Mock) -> None:
    """Перезапуск не создаёт второе письмо, единственное касание идёт без копий и PDF."""
    mailbox = ImapFollowupMailbox(sent_offer)
    sender = FollowupSender(PostgresFollowups(queued), mailbox)
    await sender.run(FRIDAY - timedelta(seconds=1))
    sent_offer.send_prepared.assert_not_called()
    await sender.run(FRIDAY)
    restarted = MailStore(queued.session, queued.mailbox, followups=queued.followups)
    sender = FollowupSender(PostgresFollowups(restarted), mailbox)
    for now in (FRIDAY, FRIDAY + timedelta(days=1), MONDAY, MONDAY + timedelta(days=1)):
        await sender.run(now)
    [first] = [call.args[0] for call in sent_offer.send_prepared.call_args_list]
    assert "Подошёл ли предложенный автомобиль" in first.get_content()
    assert "Удалось ли вам посмотреть" in first.get_content()
    assert first["In-Reply-To"] == REPLY
    assert first["References"].split() == [ORIGINAL, REPLY]
    assert first["To"] == "to@example.org" and "Cc" not in first and "Bcc" not in first
    assert not list(first.iter_attachments())
    assert "Toyota Camry" in first.get_content() and "25.12.2026 16:00" in first.get_content()
    async with queued.session.begin():
        chat = "https://t.me/test_team/7"
        await queued.session.execute(
            update(MailFeedback)
            .where(MailFeedback.mailbox == queued.mailbox)
            .values(telegram_message_id=123, call_chat=chat),
        )
        report = "".join(
            await followup_report(
                queued.session,
                queued.mailbox,
                queued.followups,
                FRIDAY - timedelta(hours=2),
                MONDAY + timedelta(hours=1),
                chat=chat,
            )
        )
        assert "Заявка #7/1" in report and "25.12 17:00 · Напоминание отправлено" in report
        assert "2/2" not in report and "1/2" not in report
        assert "Toyota Camry" in report and 'href="https://t.me/test_team/7/123"' in report
        assert "Открыто без решения — <b>1" in report and "example.org" not in report


@pytest.mark.parametrize("event", ["sent", "answer", "unthreaded", "unknown", "retry", "closed"])
async def test_morning_call_list(queued: MailStore, sent_offer: Mock, event: str) -> None:
    """Первый рабочий опрос разрешает список один раз, поздний ответ и сбои учитываются."""
    chat = "https://t.me/test_team/1"
    queued.reports_chat = chat
    queued.followups = FollowupPolicy(queued.mailbox, "live", FRIDAY.date())
    async with queued.session.begin():
        await queued.session.execute(
            update(MailFeedback).where(MailFeedback.mailbox == queued.mailbox)
            .values(telegram_message_id=42, call_chat=chat),
        )
        await queued.session.execute(
            update(MailMessage).where(MailMessage.mailbox == queued.mailbox)
            .values(
                subject="Fwd: КП",
                request_text="От: Иван <manager@example.org>\nКому: office@example.org\n"
                "Тема: КП\nИщу Toyota\nМоб. 8 (927) 108-51-90",
            ),
        )
    sender = FollowupSender(PostgresFollowups(queued), ImapFollowupMailbox(sent_offer))
    await sender.run(FRIDAY)
    first = sent_offer.send_prepared.call_args.args[0]
    assert str(first["To"]) == "manager@example.org" and "Bcc" not in first
    bot = Mock(spec=TelegramBot, send=AsyncMock(return_value=111))
    sessions = async_sessionmaker(queued.session.bind, join_transaction_mode="create_savepoint")
    calls = TelegramCallList(sessions, bot, queued.followups, chat, queued.work_hours)
    morning = MONDAY.replace(hour=9)
    for now in (morning - timedelta(days=2), morning - timedelta(minutes=1)):
        await sender.run(now)
        assert not await calls.deliver(now)
    assert not await calls.deliver(morning)
    await sender.run(morning)
    if event in ("answer", "unthreaded"):
        answer = IncomingMail(
            2, "manager@example.org", "Re: Fwd: КП", "<answer@example.org>", "Спасибо",
            references=str(first["Message-ID"]) if event == "answer" else "",
            received_at=morning,
        )
        await queued.ingest(VALIDITY, [answer])
    if event == "answer":
        async with queued.session.begin():
            notice = await queued.session.scalar(
                select(TelegramOutbox).where(TelegramOutbox.reply_to_request_id == ORIGINAL),
            )
            assert notice and notice.parts and "<blockquote>Спасибо</blockquote>" in notice.parts[0]
    if event == "closed":
        await set_action(queued, VALIDITY, 1, "closed")
    if event == "retry":
        bot.send.side_effect = [TelegramUnavailable(), 111]
        with pytest.raises(TelegramUnavailable):
            await calls.deliver(morning)
    if event == "unknown":
        bot.send.side_effect = TelegramSubmissionUnknown()
    omitted = event in ("answer", "closed", "unthreaded")
    assert await calls.deliver(morning) is not omitted
    for now in (morning + timedelta(minutes=2), MONDAY, morning + timedelta(days=1)):
        await sender.run(now)
        assert not await calls.deliver(now)
    assert sent_offer.send_prepared.call_count == 1
    assert bot.send.call_count == (0 if omitted else 2 if event == "retry" else 1)
    if not omitted:
        text = bot.send.call_args.args[1]
        assert "manager@example.org" in text and "+7 927 108-51-90" in text
        assert "№1 · Toyota Camry" in text and "https://t.me/test_team/1/42" in text
        assert "office@example.org" not in text and "to@example.org" not in text


@pytest.mark.parametrize(
    "event", ["answer", "bounce", "closed", "agreed", "declined", "mismatch", "unthreaded"]
)
async def test_stop_after_first(queued: MailStore, sent_offer: Mock, event: str) -> None:
    """Ответ, недоставка или решение менеджера останавливают сопровождение."""
    sender = FollowupSender(PostgresFollowups(queued), ImapFollowupMailbox(sent_offer))
    await sender.run(FRIDAY)
    if event in ("answer", "bounce", "unthreaded"):
        first = sent_offer.send_prepared.call_args.args[0]
        reply = IncomingMail(
            2,
            "postmaster@example.org" if event == "bounce" else "to@example.org",
            "Re: КП для copy@example.org",
            "<answer@example.org>",
            "Не подходит, замените машину",
            references="" if event == "unthreaded" else str(first["Message-ID"]),
            received_at=FRIDAY + timedelta(minutes=1),
            automated=event == "bounce",
            delivery_failure=event == "bounce",
        )
        await queued.ingest(VALIDITY, [reply])
        await queued.ingest(VALIDITY, [reply])
    else:
        await set_action(queued, VALIDITY, 1, event)
    await sender.run(MONDAY)
    assert sent_offer.send_prepared.call_count == 1
    async with queued.session.begin():
        report = "".join(
            await followup_report(
                queued.session,
                queued.mailbox,
                queued.followups,
                FRIDAY,
                MONDAY,
            )
        )
        if event == "answer":
            assert "Ответы — <b>1" in report and "Запросы замены — <b>1" in report
        if event == "bounce":
            assert "недоставка" in report and "Ответы — <b>0" in report
        if event == "unthreaded":
            assert "Возможный ответ" in report and "Ответы — <b>0" in report


@pytest.mark.parametrize("outcome", ["unknown", "before", "missing", "new_mail"])
async def test_followup_transport_failure(
    queued: MailStore, sent_offer: Mock, outcome: str
) -> None:
    """Только подтверждённый сбой до передачи допускает новую попытку SMTP."""
    if outcome == "unknown":
        sent_offer.send_prepared.side_effect = TimeoutError()
    elif outcome == "before":
        sent_offer.send_prepared.side_effect = RetryableSendError()
    elif outcome == "missing":
        sent_offer.verified_sent_thread.return_value = False
    else:
        sent_offer.verified_request.return_value = False
    sender = FollowupSender(PostgresFollowups(queued), ImapFollowupMailbox(sent_offer))
    await sender.run(FRIDAY)
    sent_offer.send_prepared.side_effect = None
    await sender.run(FRIDAY + timedelta(minutes=1))
    assert sent_offer.send_prepared.call_count == {"unknown": 1, "before": 2}.get(outcome, 0)


@pytest.mark.parametrize("recipient", ["to@example.org", "foreign@example.org"])
def test_sent_thread_recipient(imap: MagicMock, recipient: str) -> None:
    """Совпадение ID в Sent не разрешает напоминание при другом получателе."""
    mailbox = Mailbox(MailSettings("office@example.org", "fake"))
    thread = FollowupThread(1, VALIDITY, ORIGINAL, REPLY, None, "to@example.org", "КП")
    headers = (
        f"From: office@example.org\r\nTo: {recipient}\r\n"
        f"Message-ID: {REPLY}\r\nIn-Reply-To: {ORIGINAL}\r\n\r\n"
    )
    imap.uid.side_effect = [("OK", [b"24"]), ("OK", [(b"1 (UID 24 ", headers.encode())])]
    assert mailbox.verified_sent_thread(thread) == (recipient == thread.recipient)


@pytest.mark.parametrize(
    ("copy", "accepted"),
    [("manager@example.org", True), ("other@example.org", False), ("", False)],
)
def test_manager_must_have_received_offer(imap: MagicMock, copy: str, accepted: bool) -> None:
    """Одного адреса из текста пересылки недостаточно без подтверждения отправки менеджеру."""
    mailbox = Mailbox(MailSettings("office@example.org", "fake"))
    thread = FollowupThread(
        1, VALIDITY, ORIGINAL, REPLY, None, "manager@example.org", "КП", "forwarder@example.org",
    )
    headers = (
        f"From: office@example.org\r\nTo: forwarder@example.org\r\nBcc: {copy}\r\n"
        f"Message-ID: {REPLY}\r\nIn-Reply-To: {ORIGINAL}\r\n\r\n"
    )
    imap.uid.side_effect = [("OK", [b"24"]), ("OK", [(b"1 (UID 24 ", headers.encode())])]
    assert mailbox.verified_sent_thread(thread) is accepted


@pytest.mark.parametrize(
    ("extra", "answers", "safe"),
    [
        ("", b"", True),
        ("List-ID: promo.example.org", b"", False),
        ("Reply-To: other@example.org", b"", False),
        ("", b"2", False),
    ],
)
def test_inbox_verification(
    imap: MagicMock,
    extra: str,
    answers: bytes,
    safe: bool,
) -> None:
    """Запрещает новые касания по рассылке, подменённому каналу и при ответе в INBOX."""
    mailbox = Mailbox(MailSettings("office@example.org", "fake"))
    thread = FollowupThread(1, VALIDITY, ORIGINAL, REPLY, None, "to@example.org", "Camry")
    raw = (
        f"From: to@example.org\r\nTo: office@example.org\r\nMessage-ID: {ORIGINAL}\r\n"
        f"Subject: Camry\r\n{extra}\r\n\r\nCamry"
    )
    imap.response.return_value = ("UIDVALIDITY", [b"7"])
    imap.uid.side_effect = [
        ("OK", [(b"1 (UID 1 ", raw.encode())]),
        ("OK", [b"1"]),
        ("OK", [answers]),
    ]
    assert mailbox.verified_request(thread, 1) == safe


async def make_due(store: MailStore) -> None:
    """Переносит срок следующей попытки на текущий момент без ожидания таймера."""
    async with store.session.begin():
        await store.session.execute(
            update(MailPendingOutgoing)
            .where(MailPendingOutgoing.mailbox == store.mailbox)
            .values(next_attempt=func.now()),
        )


async def test_feedback_lifecycle(queued: MailStore) -> None:
    """Уже поставленное в очередь до обновления письмо и ответ обрабатываются один раз."""
    queued.reports_chat = "feedback-chat"
    assert await queued.claim_outgoing(ORIGINAL)
    await queued.sent_outgoing(ORIGINAL, 1, VALIDITY, REPLY, None)
    async with queued.session.begin():
        await queued.session.execute(
            update(MailFeedback).where(MailFeedback.mailbox == queued.mailbox).values(
                due_at=func.now(), state="pending",
            ),
        )
    mailbox = Mailbox(MailSettings(queued.mailbox, "test"))
    mailbox.send_prepared = Mock()  # type: ignore[method-assign]
    await send_feedback(queued.session, mailbox, queued.mailbox)
    async with queued.session.begin():
        feedback = await queued.session.get(MailFeedback, (queued.mailbox, ORIGINAL))
        assert feedback and feedback.state == "sent" and feedback.followup_id
        followup_id = feedback.followup_id
    response = IncomingMail(
        2, "to@example.org", "Re: КП", "<feedback@example.org>", "Подходит & спасибо",
        references=followup_id,
    )
    await queued.ingest(VALIDITY, [response])
    await queued.ingest(VALIDITY, [response])
    async with queued.session.begin():
        feedback = await queued.session.get(MailFeedback, (queued.mailbox, ORIGINAL))
        assert feedback and feedback.response_id == response.message_id
        notices = (await queued.session.scalars(
            select(TelegramOutbox).where(TelegramOutbox.mailbox == queued.mailbox),
        )).all()
        assert sum("Подходит &amp; спасибо" in (part or "") for n in notices for part in n.parts or []) == 1


@pytest.mark.parametrize("reminders", [True, False])
async def test_answer_to_offer_cancels_feedback(queued: MailStore, reminders: bool) -> None:
    """Ответ на КП до напоминания отменяет его до отправки."""
    queued.call_reminders_enabled = reminders
    assert await queued.claim_outgoing(ORIGINAL)
    await queued.sent_outgoing(ORIGINAL, 1, VALIDITY, REPLY, None)
    await queued.ingest(VALIDITY, [IncomingMail(
        2, "to@example.org", "Re: КП", "<answer@example.org>", "Спасибо",
        references=REPLY,
    )])
    async with queued.session.begin():
        feedback = await queued.session.get(MailFeedback, (queued.mailbox, ORIGINAL))
        assert feedback and feedback.state == "cancelled"


async def test_restart_and_imap_failure_do_not_duplicate_sent_reply(queued: MailStore) -> None:
    """После перезапуска и ошибки IMAP сверка завершает заявку без SMTP и второй копии."""
    mailbox = Mock(spec=Mailbox)
    mailbox.has_sent_reply.side_effect = [ImapReadError(), True]
    assert await queued.claim_outgoing(ORIGINAL)
    await queued.recover_sending()
    assert not await queued.due_outgoing()
    await make_due(queued)
    await send_queued_replies(queued, mailbox)
    assert not await queued.due_outgoing()
    await make_due(queued)
    await send_queued_replies(queued, mailbox)
    mailbox.send_prepared.assert_not_called()
    mailbox.archive_sent.assert_not_called()
    mailbox.mark_read.assert_called_once_with(1, VALIDITY)
    assert not await queued.pending_copies()
    async with queued.session.begin():
        row = await queued.session.get(MailMessage, (queued.mailbox, ORIGINAL))
        assert row and row.status == "sent" and row.processing_error is None and row.sent_at
        assert await queued.session.get(MailPendingOutgoing, (queued.mailbox, ORIGINAL)) is None


async def test_crash_during_resend_cannot_trigger_third_submission(queued: MailStore) -> None:
    """Если процесс упал во время повтора, даже пустая папка не разрешает третью отправку."""
    mailbox = Mock(spec=Mailbox)
    mailbox.has_sent_reply.return_value = False
    assert await queued.claim_outgoing(ORIGINAL)
    await queued.unknown_outgoing(ORIGINAL)
    await make_due(queued)
    assert await queued.claim_outgoing(ORIGINAL)
    assert await queued.reserve_resend(ORIGINAL)
    await queued.recover_sending()
    await make_due(queued)
    await send_queued_replies(queued, mailbox)
    mailbox.send_prepared.assert_not_called()
    await make_due(queued)
    assert not await queued.due_outgoing()


async def test_missing_reply_resends_original_offer_after_connection_recovers(
    queued: MailStore,
) -> None:
    """После отказа до передачи повторно сверяет почту и сохраняет адресатов, ID и PDF."""
    mailbox = Mock(spec=Mailbox)
    mailbox.send_prepared.side_effect = [TimeoutError(), RetryableSendError(), None]
    mailbox.has_sent_reply.side_effect = [False, False]
    await send_queued_replies(queued, mailbox)
    for _ in range(2):
        assert not await queued.due_outgoing()
        await make_due(queued)
        await send_queued_replies(queued, mailbox)
    assert not await queued.due_outgoing()
    assert mailbox.has_sent_reply.call_count == 2
    mailbox.has_sent_reply.assert_called_with(REPLY, ORIGINAL)
    sent: EmailMessage = mailbox.send_prepared.call_args.args[0]
    assert sent["Message-ID"] == REPLY and sent["In-Reply-To"] == ORIGINAL
    assert sent["To"] == "to@example.org" and sent["Bcc"] == "copy@example.org"
    assert next(sent.iter_attachments()).get_content() == b"pdf"
    mailbox.archive_sent.assert_called_once_with(sent)
    mailbox.mark_read.assert_called_once_with(1, VALIDITY)


@pytest.mark.parametrize("partial", [True, False])
async def test_partial_or_repeated_failure_stops_resending(
    queued: MailStore, partial: bool
) -> None:
    """Частичная отправка и второй обрыв без копии требуют ручной проверки даже после рестарта."""
    mailbox = Mock(spec=Mailbox)
    mailbox.send_prepared.side_effect = PartialDeliveryError() if partial else TimeoutError()
    mailbox.has_sent_reply.return_value = False
    for _ in range(4):
        await make_due(queued)
        await send_queued_replies(queued, mailbox)
        await queued.recover_sending()
    assert mailbox.send_prepared.call_count == (1 if partial else 2)
    assert mailbox.has_sent_reply.call_count == (0 if partial else 2)
    async with queued.session.begin():
        row = await queued.session.get(MailMessage, (queued.mailbox, ORIGINAL))
        assert row and row.status == "failed_or_delivery_unknown" and not row.sent_at
        assert row.processing_error and "вручную" in row.processing_error
