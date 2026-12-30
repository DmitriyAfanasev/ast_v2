"""Проверки закрытой группы без обращений к Telegram и реальной почте."""

import json
import os
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta, timezone
from decimal import Decimal
from email import policy
from email.parser import BytesParser
from unittest.mock import Mock
from uuid import uuid4
from xml.etree import ElementTree

import httpx
import pytest
from app.domain.followups import FollowupPolicy
from app.infra.database import create_engine
from app.infra.models import MailFeedback, MailMessage, MailPendingOutgoing, TelegramOutbox
from app.infra.telegram import TelegramBot, TelegramUnavailable, telegram_target
from app.mail.feedback import send_feedback
from app.mail.followup_report import OfferEvents, ReportEvent, _pages
from app.mail.models import RESEND_UNCONFIRMED
from app.mail.reports import ReportRow, daily_report, notification
from app.mail.store import MailStore
from app.mail.telegram import TelegramReports
from app.mail.worker import send_queued_replies
from app.services.mailbox import IncomingMail, Mailbox, MailSettings
from pydantic import SecretStr
from sqlalchemy import func, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

NOW = datetime(2032, 1, 3, 17, tzinfo=timezone(timedelta(hours=4)))
URL = "https://auto.ru/cars/used/sale/123/?a=1&b=2"
PDF = b"%PDF-1.7\n\xff\x00\n%%EOF"


def _document_caption(request: httpx.Request) -> str:
    """Проверяет адресата, разметку и побайтовое совпадение PDF с письмом."""
    assert request.url.path.endswith("/sendDocument")
    header = f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode()
    message = BytesParser(policy=policy.default).parsebytes(header + request.content)
    fields = {
        part.get_param("name", header="content-disposition"): part for part in message.iter_parts()
    }
    assert fields["chat_id"].get_payload(decode=True) == b"-123"
    assert fields["parse_mode"].get_payload(decode=True) == b"HTML"
    document = fields["document"]
    assert document.get_content_type() == "application/pdf"
    assert document.get_filename() == "offer.pdf"
    assert document.get_payload(decode=True) == PDF
    caption = fields["caption"].get_payload(decode=True)
    assert isinstance(caption, bytes)
    return caption.decode()


@pytest.mark.parametrize(
    ("link", "chat", "topic"),
    [
        ("https://t.me/test_team/1", "@test_team", None),
        ("https://t.me/test_team/1/95", "@test_team", None),
        ("https://t.me/test_team/7/13", "@test_team", 7),
        ("https://t.me/c/1234567890/7", "-1001234567890", 7),
    ],
)
async def test_bot_routes_topic_links(link: str, chat: str, topic: int | None) -> None:
    """Направляет отчёт в общую тему, а ручной поиск в тему из ссылки на сообщение."""

    def respond(request: httpx.Request) -> httpx.Response:
        """Проверяет параметры адресата в запросе Bot API."""
        payload = json.loads(request.content)
        if request.url.path.endswith("/getChat"):
            assert payload == {"chat_id": chat}
            return httpx.Response(
                200,
                json={"ok": True, "result": {"type": "supergroup", "id": -1001234567890}},
            )
        assert payload["chat_id"] == "-1001234567890"
        if topic is None:
            assert "message_thread_id" not in payload
        else:
            assert payload["message_thread_id"] == topic
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        await TelegramBot(client, SecretStr("fake")).send(link, "Тест")
    group = "test_team" if chat.startswith("@") else "c/1234567890"
    assert telegram_target(link).message_link(42) == f"https://t.me/{group}/{topic or 1}/42"


@pytest.mark.parametrize("kind", ["private", "channel", None])
async def test_bot_blocks_non_group_destinations(kind: str | None) -> None:
    """Блокирует текст и PDF, если Telegram не подтвердил группу сотрудников."""

    def respond(request: httpx.Request) -> httpx.Response:
        """Разрешает только проверку адресата без отправки данных заявки."""
        assert request.url.path.endswith("/getChat")
        assert json.loads(request.content) == {"chat_id": "@test_team"}
        result = {"type": kind, "id": 123 if kind == "private" else -123}
        return httpx.Response(200, json={"ok": True, "result": result})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        bot = TelegramBot(client, SecretStr("fake"))
        for attachment in (None, PDF):
            with pytest.raises(TelegramUnavailable):
                await bot.send("@test_team", "Заявка", pdf=attachment)


def test_followup_sections_keep_each_offer_once() -> None:
    """Замена входит в ответы, а заявка видна только в одном разделе с полной историей."""
    earlier = NOW - timedelta(hours=1)
    sent = ReportEvent(earlier, "КП отправлено")
    open_offer = ReportEvent(earlier, "Открыта без решения")
    reminder = ReportEvent(NOW, "Напоминание отправлено")
    answer = ReportEvent(NOW, "Получен ответ")
    replacement = ReportEvent(NOW, "Запрошена замена")
    error = ReportEvent(NOW, "Ошибка", "Проверить адрес")
    groups = [
        OfferEvents("7/1", "BMW X3", None, [sent, answer]),
        OfferEvents("7/2", "Camry", URL, [sent, answer, replacement]),
        OfferEvents("7/3", "RAV4", None, [open_offer, reminder]),
        OfferEvents("7/4", "X5", None, [open_offer, error]),
    ]
    (page,) = _pages(groups, NOW)
    assert "Ответы — <b>2</b>" in page and "Запросы замены — <b>1</b>" in page
    assert page.count("Заявка #") == 4 and page.count("КП отправлено</p>") == 2
    assert page.index("🔴") < page.index("#7/4") < page.index("🟠") < page.index("#7/2")
    assert page.index("#7/2") < page.index("🟡") < page.index("#7/3") < page.index("🟢")
    assert page.index("🟢") < page.index("#7/1") and "🔵" not in page
    assert "Проверить адрес" in page and "Напоминание отправлено" in page
    assert "a=1&amp;b=2" in page


def test_followup_sections_continue_without_split_offers() -> None:
    """Перенос сохраняет заголовок раздела, ссылку и время на странице самой заявки."""
    groups = [
        OfferEvents(
            f"7/{uid}",
            "BMW X3",
            f"https://t.me/team/1/{uid}",
            [ReportEvent(NOW, "Напоминание отправлено")],
        )
        for uid in range(60)
    ]
    pages = _pages(groups, NOW)
    assert len(pages) > 1
    assert "".join(pages).count("Напоминания — <b>60</b>") == 1
    for page in pages:
        assert len(page.encode("utf-16-le")) <= 8000 and "🔵" in page
        assert page.count("Заявка #") == page.count("17:00 · Напоминание отправлено") > 0
    for group in groups:
        assert sum(f'href="{group.link}"' in page for page in pages) == 1


def test_report_preserves_rows_and_escapes_untrusted_text() -> None:
    """Длинная сводка сохраняет каждую заявку, не пропускает разметку и чужие ссылки."""
    rows = [
        ReportRow(
            i,
            "<b>Тема</b>",
            "sent" if i <= 80 else "no_offer",
            listing_url="https://external.example.org",
            received_at=NOW - timedelta(minutes=i),
        )
        for i in range(1, 150)
    ]
    pages = daily_report(rows, NOW)
    assert len(pages) > 1
    assert all(len(page.encode("utf-16-le")) <= 8192 for page in pages)
    assert all(page.count("<table") == page.count("</table>") for page in pages)
    header = "<th>Авто</th><th>Город</th><th>Цена</th><th>Цена в КП</th><th>Статус</th>"
    assert all(header in page for page in pages)
    text = "\n".join(pages)
    assert text.count("&lt;b&gt;Тема&lt;/b&gt;") == len(rows)
    assert "№" not in text
    assert "external.example.org" not in text
    assert text.count("<td>Нет вариантов</td>") == 69
    assert text.count("<td>Отправлено</td>") == 80
    assert text.count("<tr><td>") == len(rows)
    legacy = ReportRow(150, "Старое КП", "sent", received_at=NOW)
    current = ReportRow(151, "Новое КП", "sent", price_rub=Decimal(5000000), received_at=NOW)
    assert "Сумма отправленных КП" not in daily_report([legacy, current], NOW)[0]


def test_report_keeps_search_conditions_out_of_vehicle_names() -> None:
    """Различает отсутствие вариантов, ошибку поиска и неподтверждённую отправку."""
    rows = [
        ReportRow(
            1,
            "Toyota Land Cruiser 300",
            "no_offer",
            received_at=NOW,
            search_summary="Год выпуска — от 2024 • Пробег — до 10 000 км",
        ),
        ReportRow(
            2,
            "Запрос КП",
            "failed_or_delivery_unknown",
            received_at=NOW,
            search_summary="Поиск по запросу «Audi Q7»\n• Год выпуска — от 2023",
        ),
        ReportRow(
            3,
            "Запрос КП",
            "failed_or_delivery_unknown",
            vehicle="Mercedes-Benz GLE",
            listing_city="Самара",
            listing_price_rub=Decimal(8500000),
            price_rub=Decimal(8700000),
            received_at=NOW,
        ),
    ]
    rows.extend(
        [
            ReportRow(4, "Отмена сегодня", "cancelled", received_at=NOW),
            ReportRow(5, "Отмена вчера", "cancelled", received_at=NOW - timedelta(days=1)),
        ],
    )
    (report,) = daily_report(rows, NOW)
    assert "Заявок <b>3</b>" in report
    assert "Отмена" not in report
    assert "Год выпуска" not in report
    toyota, audi, mercedes = report.split("<tr><td>")[1:]
    assert "Toyota Land Cruiser 300" in toyota and "<td>Нет вариантов</td>" in toyota
    assert "Audi Q7" in audi and "<td>Ошибка</td>" in audi
    assert "Mercedes-Benz GLE" in mercedes and "<td>Нет подтверждения</td>" in mercedes
    assert "Самара" in report and "8 500 000 ₽" in report and "8 700 000 ₽" in report


def test_unconfirmed_resend_shows_created_offer_without_delivery_claim() -> None:
    """Скрывает предупреждение о повторе, сохраняя данные КП и другие ошибки доставки."""
    row = ReportRow(
        4,
        "Подбор Mercedes-Benz GLE",
        "delivery_unknown",
        vehicle="Mercedes-Benz GLE, 2024",
        listing_city="Самара",
        listing_price_rub=Decimal(8500000),
        price_rub=Decimal(8700000),
    )
    (text,) = notification(row, reason=RESEND_UNCONFIRMED)
    assert text.splitlines()[0] == "<b>КП создано</b>"
    assert RESEND_UNCONFIRMED not in text and "Отправлено на" not in text
    assert "8 500 000 ₽" in text and "8 700 000 ₽" in text and "Самара" in text
    partial = "SMTP принял письмо для части адресатов. Проверьте вручную."
    assert partial in notification(row, reason=partial)[0]


def test_sent_notice_keeps_partial_search_failure_private_recipients() -> None:
    """Сбой площадки виден при готовом КП, адреса получателей в группу не попадают."""
    row = ReportRow(
        12,
        "Подбор BMW",
        "sent",
        "BMW X5, 2025",
        Decimal("4923000.80"),
        URL,
        search_providers={"avito": "failed", "drom": "done"},
    )
    recipients = tuple(f"office{i}@example.org" for i in range(200))
    pages = notification(row, recipients=recipients, with_pdf=True)
    caption = "".join(ElementTree.fromstring(f"<root>{pages[0]}</root>").itertext())
    assert len(caption.encode("utf-16-le")) <= 2048
    text = "\n".join(pages)
    assert "4 923 001 ₽" in text and "BMW X5, 2025" in text
    assert "Подбор BMW" in text and "№" not in text
    assert "avito" in text and "drom" not in text
    assert "Отправлено на" not in text and "example.org" not in text
    assert len(pages) == 1


def test_search_parameters_only_for_unsent_offers() -> None:
    """Убирает фильтры из отправленного КП и сохраняет их для ручного поиска."""
    row = ReportRow(
        1,
        "Подбор автомобиля",
        "sent",
        vehicle="BMW X5",
        search_summary="Поиск по запросу «BMW X5» • Год выпуска — от 2023 • Цвет — чёрный",
    )
    (text,) = notification(row, recipients=("client@example.org",))
    assert "<b>Обращение</b>\nПодбор автомобиля" in text
    assert "Параметры поиска" not in text and "Год выпуска" not in text
    (failed,) = notification(replace(row, status="failed"))
    assert "<b>Параметры поиска</b>\nПоиск по запросу «BMW X5»\n• Год" in failed
    assert "\n\n<b>Предложение</b>\n" in text
    assert "Отправлено на" not in text and "client@example.org" not in text


@pytest.fixture
async def sessions() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Изолирует заявки и очередь каждого теста во внешней транзакции PostgreSQL."""
    url = os.getenv("TEST_MAIL_DATABASE_URL")
    if not url:
        pytest.skip("Нужен выделенный PostgreSQL с применёнными миграциями")
    engine = create_engine(url)
    try:
        async with engine.connect() as connection:
            await connection.begin()
            yield async_sessionmaker(
                connection,
                join_transaction_mode="create_savepoint",
                expire_on_commit=False,
            )
    finally:
        await engine.dispose()


@pytest.mark.parametrize("reconcile", [True, False])
async def test_confirmed_mail_and_telegram_retry(
    sessions: async_sessionmaker[AsyncSession],
    reconcile: bool,
) -> None:
    """Подтверждение через SMTP или IMAP создаёт одно уведомление, повтор не трогает почту."""
    sent: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Имитирует ограничение частоты при первой попытке."""
        if request.url.path.endswith("/getChat"):
            return httpx.Response(200, json={"ok": True, "result": {"type": "group", "id": -123}})
        sent.append(_document_caption(request))
        if len(sent) == 1:
            return httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 15}})
        return httpx.Response(200, json={"ok": True})

    address = f"{uuid4()}@example.org"
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client,
        sessions() as session,
    ):
        bot = TelegramBot(client, SecretStr("fake"))
        reports = TelegramReports(sessions, bot, address, "-123", time(17), "Europe/Samara")
        store = MailStore(session, address, "-123")
        await store.ensure_cursor()
        await store.initialize_cursor(1, 0)
        mail = IncomingMail(1, "to@example.org", "Заявка", "<1@example.org>", "copy@example.org")
        await store.ingest(1, [mail])
        claim = await store.claim_message(1)
        assert claim
        await store.set_category(claim, "request")
        message = Mailbox(MailSettings(address, "test")).build_reply(mail, "КП", PDF)
        await store.queue_reply(
            claim,
            message.as_bytes(),
            "КП",
            PDF,
            vehicle="Audi Q5",
            price_rub=Decimal(5000000),
            listing_price_rub=Decimal(4600000),
            listing_city="Казань",
            listing_url=URL,
            search_summary="Поиск по запросу «Audi Q5» • Год выпуска — от 2023",
        )
        mailbox = Mock(spec=Mailbox)
        if reconcile:
            assert await store.claim_outgoing(mail.message_id)
            mailbox.has_sent_reply.return_value = True
            await store.recover_sending()
            async with session.begin():
                await session.execute(
                    update(MailPendingOutgoing)
                    .where(MailPendingOutgoing.mailbox == address)
                    .values(next_attempt=func.now()),
                )
        await reports.deliver(NOW)
        assert not sent
        await send_queued_replies(store, mailbox)
        await reports.deliver(NOW)
        await reports.deliver(NOW + timedelta(seconds=14))
        assert len(sent) == 1
        await reports.deliver(NOW + timedelta(seconds=16))
        await reports.deliver(NOW + timedelta(minutes=5))
        assert len(sent) == 2 and sent[0] == sent[1]
        assert "to@example.org" not in sent[0] and "copy@example.org" not in sent[0]
        assert "Audi Q5" in sent[0] and "5 000 000 ₽" in sent[0]
        assert "Казань" in sent[0] and "4 600 000 ₽" in sent[0]
        assert 'a=1&amp;b=2">Audi Q5</a>' in sent[0]
        assert "Год выпуска — от 2023" not in sent[0]
        assert mailbox.send_prepared.call_count == (0 if reconcile else 1)


@pytest.mark.parametrize("reject_pdf", [False, True])
async def test_unconfirmed_pdf_with_continuation(
    sessions: async_sessionmaker[AsyncSession],
    reject_pdf: bool,
) -> None:
    """При неизвестной доставке файл уходит один раз, отказ Telegram не скрывает текст."""
    address = f"{uuid4()}@example.org"
    captions: list[str] = []
    texts: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Разделяет загрузку документа и текстовые сообщения."""
        if request.url.path.endswith("/getChat"):
            return httpx.Response(200, json={"ok": True, "result": {"type": "group", "id": -123}})
        if request.url.path.endswith("/sendDocument"):
            captions.append(_document_caption(request))
            if reject_pdf:
                return httpx.Response(403, json={"ok": False})
        else:
            texts.append(json.loads(request.content)["text"])
        return httpx.Response(200, json={"ok": True})

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client,
        sessions() as session,
    ):
        bot = TelegramBot(client, SecretStr("fake"))
        reports = TelegramReports(sessions, bot, address, "-123", time(17), "Europe/Samara")
        store = MailStore(session, address, "-123")
        await store.ensure_cursor()
        await store.initialize_cursor(1, 0)
        mail = IncomingMail(1, "to@example.org", "Заявка", "<1@example.org>", "Запрос")
        await store.ingest(1, [mail])
        claim = await store.claim_message(1)
        assert claim
        await store.set_category(claim, "request")
        await store.queue_reply(claim, b"mail", "КП", PDF, vehicle="Audi Q5")
        assert await store.claim_outgoing(mail.message_id)
        reason = "🚗" * 510
        await store.unknown_outgoing(mail.message_id, manual_reason=reason)
        for offset in (0, 5, 10):
            await reports.deliver(NOW + timedelta(seconds=offset))
        assert len(captions) == 1
        assert "КП создано" in captions[0] and "отправлено" not in captions[0]
        assert "Audi Q5" in captions[0]
        assert len(texts) == (2 if reject_pdf else 1)
        assert reason in texts[-1]
        if reject_pdf:
            assert captions[0] in texts[0] and "Не удалось прикрепить PDF" in texts[0]


async def test_feedback_replies_to_sent_offer(sessions: async_sessionmaker[AsyncSession]) -> None:
    """Уведомление об ответе ссылается на ранее отправленный документ с КП."""
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Подтверждает документ и обычное сообщение с разными ID."""
        if request.url.path.endswith("/getChat"):
            return httpx.Response(200, json={"ok": True, "result": {"type": "group", "id": -123}})
        requests.append(request)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 100 + len(requests)}})

    address = f"{uuid4()}@example.org"
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client, sessions() as session:
        reports = TelegramReports(sessions, TelegramBot(client, SecretStr("fake")), address, "-123", time(17), "Europe/Samara")
        store = MailStore(session, address, "-123")
        await store.ensure_cursor()
        await store.initialize_cursor(1, 0)
        mail = IncomingMail(1, "to@example.org", "Заявка", "<1@example.org>", "Запрос")
        await store.ingest(1, [mail])
        claim = await store.claim_message(1)
        assert claim
        await store.queue_reply(claim, b"mail", "КП", PDF)
        assert await store.claim_outgoing(mail.message_id)
        await store.sent_outgoing(mail.message_id, 1, 1, "<offer@example.org>", None)
        async with session.begin():
            await session.execute(update(MailFeedback).where(
                MailFeedback.mailbox == address,
            ).values(followup_id="<followup@example.org>", state="sent"))
        await store.ingest(1, [IncomingMail(
            2, "to@example.org", "Re: Заявка", "<response@example.org>", "Спасибо",
            references="<followup@example.org>",
        )])
        async with session.begin():
            await session.execute(update(TelegramOutbox).where(
                TelegramOutbox.mailbox == address,
                TelegramOutbox.pdf_message_id == mail.message_id,
            ).values(next_attempt=NOW + timedelta(seconds=30)))
        await reports.deliver(NOW)
        assert not requests
        await reports.deliver(NOW + timedelta(seconds=31))
        await reports.deliver(NOW + timedelta(seconds=31))
        await reports.deliver(NOW + timedelta(seconds=47))
        assert len(requests) == 2
        assert requests[0].url.path.endswith("/sendDocument")
        payload = json.loads(requests[1].content)
        assert payload["reply_to_message_id"] == 101
        assert "Спасибо" in payload["text"]


async def test_summary_cutoff_and_search_error(sessions: async_sessionmaker[AsyncSession]) -> None:
    """Учитывает только запросы, сохраняет позднюю заявку и не дублирует отчёт при рестарте."""
    address = f"{uuid4()}@example.org"
    messages: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Принимает сообщения только в тестовом транспорте."""
        if request.url.path.endswith("/getChat"):
            return httpx.Response(200, json={"ok": True, "result": {"type": "group", "id": -123}})
        payload = json.loads(request.content)
        if "rich_message" in payload:
            assert request.url.path.endswith("/sendRichMessage")
            messages.append(payload["rich_message"]["html"])
        else:
            messages.append(payload["text"])
        return httpx.Response(200, json={"ok": True})

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client,
        sessions() as session,
    ):
        reports = TelegramReports(
            sessions,
            TelegramBot(client, SecretStr("fake")),
            address,
            "-123",
            time(17),
            "Europe/Samara",
        )
        store = MailStore(session, address, "-123")
        await store.ensure_cursor()
        await store.initialize_cursor(1, 0)
        mail = IncomingMail(
            1,
            "to@example.org",
            "Audi Q5",
            "<1@example.org>",
            "частная переписка",
            received_at=NOW - timedelta(hours=2),
        )
        await store.ingest(1, [mail])
        claim = await store.claim_message(1)
        assert claim
        await store.set_category(claim, "request")
        await store.finish_message(
            claim, "failed_or_delivery_unknown", processing_error="Таймаут поиска"
        )
        await reports.deliver(NOW)
        assert "Таймаут поиска" in messages[0] and "частная переписка" not in messages[0]
        async with session.begin():
            for uid, hour, category in [(2, 1, "request"), (3, -1, "other"), (4, -1, "request")]:
                session.add(
                    MailMessage(
                        mailbox=address,
                        message_id=str(uid),
                        uid=uid,
                        category=category,
                        received_at=NOW + timedelta(hours=hour),
                        offer_vehicle=f"BMW X{uid}",
                        offer_price_rub=Decimal(4000000),
                        listing_price_rub=Decimal(3700000),
                        listing_city="Самара",
                        listing_url=URL,
                        status="sent",
                    ),
                )
        await reports.schedule(NOW - timedelta(minutes=1))
        await reports.deliver(NOW)
        assert len(messages) == 1
        await reports.schedule(NOW)
        await reports.deliver(NOW)
        await reports.schedule(NOW + timedelta(hours=1))
        await reports.deliver(NOW + timedelta(hours=1))
        assert len(messages) == 2
        assert "15:00" not in messages[1] and "17:00" not in messages[1]
        assert "<td>Ошибка</td>" in messages[1] and "Самара" in messages[1]
        assert "Сумма отправленных КП" not in messages[1]
        assert messages[1].count("4 000 000 ₽") == 1
        assert (
            "BMW X4</a></td><td>Самара</td><td>3 700 000 ₽</td>"
            "<td><b>4 000 000 ₽</b></td><td>Отправлено</td>" in messages[1]
        )
        assert (
            "BMW X4" in messages[1]
            and "4 000 000 ₽" in messages[1]
            and 'a=1&amp;b=2">BMW X4</a>' in messages[1]
        )
        assert "BMW X3" not in messages[1] and "BMW X2" not in messages[1]
        tomorrow = NOW + timedelta(days=1)
        await reports.schedule(tomorrow)
        await reports.deliver(tomorrow)
        await reports.deliver(tomorrow + timedelta(seconds=5))
        assert "Вчера после сводки" in messages[3]
        assert "BMW X2" in messages[3] and "BMW X4" not in messages[3]


def _document_buttons(request: httpx.Request) -> list[list[dict[str, str]]]:
    """Достаёт клавиатуру из формы с PDF для проверки кнопок сопровождения."""
    header = f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode()
    message = BytesParser(policy=policy.default).parsebytes(header + request.content)
    part = next(
        item
        for item in message.iter_parts()
        if item.get_param("name", header="content-disposition") == "reply_markup"
    )
    payload = part.get_payload(decode=True)
    assert isinstance(payload, bytes)
    buttons: list[list[dict[str, str]]] = json.loads(payload)["inline_keyboard"]
    return buttons


async def test_offer_claim_button_is_sent_with_pdf() -> None:
    """При отправке КП кнопка закрепления входит в сообщение с PDF."""

    def respond(request: httpx.Request) -> httpx.Response:
        """Проверяет разметку кнопки в multipart-запросе."""
        if request.url.path.endswith("/getChat"):
            return httpx.Response(200, json={"ok": True, "result": {"type": "group", "id": -123}})
        assert _document_buttons(request)[0][0]["callback_data"] == "claim"
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 42}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        await TelegramBot(client, SecretStr("fake")).send("-123", "КП", pdf=PDF, claim_button=True)


async def test_offer_reminders_follow_original_message(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    """Старое нажатие не назначает сотрудника, ответ сохраняет владельца без кнопки письма."""
    address, chat = f"{uuid4()}@example.org", "https://t.me/test_team/1"
    followups = FollowupPolicy(address, "control", NOW.date(), "to@example.org")
    group = {"type": "supergroup", "id": -1001234567890, "username": "test_team"}
    alerts: list[str] = []
    keyboards: list[list[str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Принимает только одно КП, правки его кнопок и ответы на нажатия."""
        method = request.url.path.rsplit("/", 1)[-1]
        if method == "getChat":
            return httpx.Response(200, json={"ok": True, "result": group})
        if method == "answerCallbackQuery":
            alerts.append(json.loads(request.content)["text"])
            return httpx.Response(200, json={"ok": True})
        if method == "sendDocument":
            assert not keyboards
            buttons = _document_buttons(request)
            assert len(buttons) == 1
        else:
            assert method == "editMessageReplyMarkup"
            body = json.loads(request.content)
            assert body["message_id"] == 101
            buttons = body["reply_markup"]["inline_keyboard"]
        keyboards.append([row[0]["text"] for row in buttons])
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 101}})

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client,
        sessions() as session,
    ):
        reports = TelegramReports(
            sessions, TelegramBot(client, SecretStr("fake")), address, chat, time(17),
            "Europe/Samara", followups=followups,
        )
        store = MailStore(session, address, chat, followups=followups)
        await store.ensure_cursor()
        await store.initialize_cursor(1, 0)
        mail = IncomingMail(1, "to@example.org", "Camry", "<1@example.org>", "Camry")
        await store.ingest(1, [mail])
        claim = await store.claim_message(1)
        assert claim
        await store.set_category(claim, "request")
        await store.queue_reply(claim, b"mail", "КП", PDF, vehicle="Toyota Camry")
        assert await store.claim_outgoing(mail.message_id)
        await store.sent_outgoing(mail.message_id, 1, 1, "<kp@example.org>", None)
        async with session.begin():
            await session.execute(
                update(MailMessage).where(MailMessage.mailbox == address)
                .values(sent_at=NOW - timedelta(hours=1)),
            )
        await reports.deliver(NOW)
        assert keyboards[0] == ["Взять в работу"]
        callback: dict[str, object] = {
            "id": "click", "from": {"id": 4, "first_name": "Иван"},
            "message": {"chat": group, "message_id": 101},
        }
        await reports.handle_update({"callback_query": {**callback, "data": "followup"}})
        assert "Заявка №1" in alerts[-1] and "Напоминание" not in alerts[-1]
        await reports.handle_claim({**callback, "data": "claim", "from": {"id": 5, "first_name": "Ян"}})
        assert "Ян" in keyboards[-1][0] and len(keyboards[-1]) == 1
        async with session.begin():
            await session.execute(
                update(MailFeedback).where(MailFeedback.mailbox == address)
                .values(first_at=NOW, first_id="<first@example.org>"),
            )
        await reports.sync_offers(NOW)
        assert len(keyboards[-1]) == 1
        reply = IncomingMail(
            2, mail.sender, "Re: Camry", "<answer@example.org>", "Спасибо",
            references="<first@example.org>", received_at=NOW + timedelta(minutes=5),
        )
        await store.ingest(1, [reply])
        await reports.sync_offers(NOW + timedelta(minutes=6))
        assert "Ян" in keyboards[-1][0]
        assert keyboards[-1][1:] == ["Ответ получен · 03.01 17:05"]
        await reports.sync_offers(NOW + timedelta(minutes=7))
        assert len(keyboards) == 4


async def test_claim_keeps_first_employee(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    """Первый сотрудник остаётся ответственным при повторном и чужом нажатиях."""
    address = f"{uuid4()}@example.org"
    async with sessions.begin() as session:
        session.add(
            MailFeedback(
                mailbox=address,
                request_id="request",
                offer_id="offer",
                due_at=NOW,
                state="pending",
                telegram_message_id=42,
            )
        )
    answers: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Сохраняет ответы на нажатия кнопки."""
        if request.url.path.endswith("/answerCallbackQuery"):
            answers.append(json.loads(request.content)["text"])
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        reports = TelegramReports(
            sessions,
            TelegramBot(client, SecretStr("fake")),
            address,
            "-123",
            time(17),
            "Europe/Samara",
        )
        for user_id in (1, 1, 2):
            await reports.handle_claim(
                {
                    "id": str(user_id),
                    "from": {"id": user_id, "first_name": f"Сотрудник {user_id}"},
                    "message": {"message_id": 42, "chat": {"id": -123, "type": "group"}},
                }
            )
    async with sessions() as session:
        feedback = await session.get(MailFeedback, (address, "request"))
        assert feedback is not None
        assert feedback.assignee_telegram_id == 1
    assert "закреплена" in answers[0]
    assert "уже взяли" in answers[1]
    assert "Сотрудник 1" in answers[2]


@pytest.mark.parametrize("action", ["called", "postpone", "reply", "paused", "pause_after_send"])
async def test_group_call_lifecycle(
    sessions: async_sessionmaker[AsyncSession],
    action: str,
) -> None:
    """Проверяет звонки и независимое закрепление КП до, во время и после паузы."""
    address = f"{uuid4()}@example.org"
    calls: list[str] = []
    paused = action in {"paused", "pause_after_send"}

    def respond(request: httpx.Request) -> httpx.Response:
        """Фиксирует только публикации задач в группе."""
        if request.url.path.endswith("/getChat"):
            return httpx.Response(200, json={"ok": True, "result": {"type": "group", "id": -123}})
        if request.url.path.endswith("/sendDocument"):
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 101}})
        payload = json.loads(request.content)
        if request.url.path.endswith("/sendMessage"):
            assert payload["chat_id"] == "-123" and payload["reply_to_message_id"] == 101
            calls.append(payload["text"])
            assert "Позвонил" in str(payload["reply_markup"])
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 102}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        reports = TelegramReports(
            sessions,
            TelegramBot(client, SecretStr("fake")),
            address,
            "-123",
            time(17),
            "Europe/Samara",
            call_reminders_enabled=not paused,
        )
        async with sessions() as session:
            store = MailStore(session, address, "-123", call_reminders_enabled=action != "paused")
            await store.ensure_cursor()
            await store.initialize_cursor(1, 0)
            mail = IncomingMail(1, "to@example.org", "Заявка", "<1@example.org>", "Запрос")
            await store.ingest(1, [mail])
            claim = await store.claim_message(1)
            assert claim
            await store.queue_reply(claim, b"mail", "КП", PDF, vehicle="Audi Q7")
            assert await store.claim_outgoing(mail.message_id)
            await store.sent_outgoing(mail.message_id, 1, 1, "<offer@example.org>", None)
            await reports.deliver(NOW)
            async with session.begin():
                await session.execute(
                    update(MailFeedback).where(MailFeedback.mailbox == address).values(
                        due_at=datetime(2020, 1, 1, tzinfo=UTC),
                    ),
                )
            await send_feedback(session, Mock(spec=Mailbox), address)
            if action != "paused":
                await reports.deliver(NOW)
                await reports.deliver(NOW)

            async def click(user: int, data: str) -> None:
                """Нажимает кнопку под КП или опубликованной задачей."""
                await reports.handle_claim(
                    {
                        "id": str(user),
                        "data": data,
                        "from": {"id": user, "first_name": f"Сотрудник {user}"},
                        "message": {
                            "message_id": 101 if paused else 102,
                            "chat": {"id": -123, "type": "group"},
                        },
                    },
                )

            await click(1, "claim")
            if paused:
                await send_feedback(session, Mock(spec=Mailbox), address)
                await replace(reports, call_reminders_enabled=True).deliver(NOW)
                assert not calls
                async with session.begin():
                    task = await session.get(
                        MailFeedback, (address, mail.message_id), populate_existing=True,
                    )
                    assert task and task.assignee_telegram_id == 1 and task.call_message_id is None
                return
            assert len(calls) == 1 and "Audi Q7" in calls[0]
            await click(2, "called")
            if action == "reply":
                await store.ingest(1, [
                    IncomingMail(
                        2, mail.sender, "Re: КП", "<2>", "Да", references="<offer@example.org>",
                    ),
                ])
            else:
                await click(1, action)
            await click(1, "called")
            await reports.deliver(NOW)
            async with session.begin():
                task = await session.get(
                    MailFeedback, (address, mail.message_id), populate_existing=True,
                )
                assert task and task.assignee_telegram_id == 1
                assert task.state == {
                    "called": "called", "postpone": "call_pending", "reply": "cancelled",
                }[action]
                assert task.call_message_id is None and not task.call_dirty
                if action == "postpone":
                    assert task.due_at > datetime.now(UTC)
