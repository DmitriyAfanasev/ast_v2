import json
from datetime import time, timedelta
from decimal import Decimal
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from app.infra.models import MailFeedback, MailMessage, MailPendingOutgoing, TelegramOutbox
from app.infra.telegram import TelegramBot
from app.mail.store import MailStore
from app.mail.telegram import TelegramReports
from app.mail.worker import send_queued_replies
from app.services.mailbox import IncomingMail, Mailbox, MailSettings
from pydantic import SecretStr
from sqlalchemy import func, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from support.telegram import NOW, PDF, URL, _document_caption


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
