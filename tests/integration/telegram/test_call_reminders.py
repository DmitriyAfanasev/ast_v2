import json
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from app.domain.followups import FollowupPolicy
from app.infra.models import MailFeedback, MailMessage
from app.infra.telegram import TelegramBot
from app.mail.feedback import send_feedback
from app.mail.store import MailStore
from app.mail.telegram import TelegramReports
from app.services.mailbox import IncomingMail, Mailbox
from pydantic import SecretStr
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from support.telegram import NOW, PDF, _document_buttons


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
        await reports.handle_claim({**callback, "data": "followup"})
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
