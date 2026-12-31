"""Проверки изоляции чатов и единого владельца аккаунта."""

import asyncio
import os
from pathlib import Path
from secrets import randbits
from uuid import uuid4

import pytest
from app.accounts.cabinet import Cabinet
from app.accounts.channels import Chat
from app.core.config import Settings
from app.infra.auth import AuthStore
from app.infra.bot_state import BotState
from app.infra.bot_updates import Update
from app.infra.channels import ChannelStore
from app.infra.database import create_engine
from app.infra.files import LocalFiles
from app.infra.models import QuoteOutbox, QuoteRecord, User
from app.infra.postgres import PostgresQuotes
from app.infra.verification_mail import SmtpVerificationMail
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import async_sessionmaker


def test_private_messages_only() -> None:
    """Отсекает групповые команды и различает идентификаторы разных платформ."""
    telegram = Update.model_validate(
        {
            "update_id": 7,
            "message": {
                "chat": {"id": 42, "type": "private"},
                "from": {"id": 42},
                "text": "/login",
            },
        },
    )
    assert telegram.parse("telegram") == (Chat("telegram", 42), "7", "/login")
    assert telegram.message and telegram.message.chat
    telegram.message.text = "/start login"
    assert telegram.parse("telegram") == (Chat("telegram", 42), "7", "/login")
    telegram.message.chat.type = "group"
    assert telegram.parse("telegram") is None
    start = Update.model_validate(
        {
            "update_type": "bot_started",
            "user": {"user_id": 42},
            "timestamp": 123,
            "payload": "login",
        },
    )
    assert start.parse("max") == (Chat("max", 42), "start:42:123", "/login")
    start.payload = "register"
    assert start.parse("max") == (Chat("max", 42), "start:42:123", "/start")
    other = Update.model_validate(
        {
            "update_type": "message_created",
            "message": {
                "recipient": {"chat_type": "dialog"},
                "sender": {"user_id": 42},
                "body": {"mid": "abc", "text": "/login"},
            },
        },
    )
    assert other.parse("max") == (Chat("max", 42), "abc", "/login")
    assert other.message and other.message.recipient
    other.message.recipient.chat_type = "chat"
    assert other.parse("max") is None


async def test_channel_identity_and_single_use(tmp_path: Path) -> None:
    """Проверяет вход без почты, конкуренцию, срок, повтор и привязку существующей почты."""
    url = os.getenv("TEST_AUTH_DATABASE_URL")
    if not url:
        pytest.skip("Требуется отдельная тестовая база PostgreSQL")
    engine = create_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    tg = Chat("telegram", randbits(52))
    other = Chat("max", tg.subject)
    address = f"{uuid4()}@example.org"
    async with sessions() as db, sessions() as db2:
        accounts = ChannelStore(db)
        second = ChannelStore(db2)
        auth = AuthStore(db)
        quotes = PostgresQuotes(db)
        cabinet = Cabinet(
            accounts,
            BotState(db),
            auth,
            quotes,
            LocalFiles(str(tmp_path)),
            SmtpVerificationMail(Settings()),
        )
        welcome = await cabinet.respond(tg, "/start")
        assert any(b.action == "/register" for row in welcome.rows for b in row)
        assert await accounts.member(tg) is None
        registered = await asyncio.gather(accounts.register(tg), second.register(tg))
        assert sorted(registered) == [False, True]
        member = await accounts.member(tg)
        assert member
        existing = await auth.create_user(address, "test-password")
        try:
            token = await accounts.issue(tg, "login")
            assert token and not await accounts.confirm(other, token)
            session = await accounts.login(token, None)
            assert session
            logged = await auth.get_user(session)
            assert logged and logged["id"] == member.id
            assert not await accounts.login(token, None)
            expired = await accounts.issue(tg, "login")
            async with db.begin():
                await db.execute(
                    text(
                        "UPDATE auth_channel_codes SET created=now()-interval '6 minutes' WHERE user_id=:uid",
                    ),
                    {"uid": member.id},
                )
            assert expired and not await accounts.login(expired, None)
            code = await accounts.email(other, address)
            assert code and not await accounts.confirm(tg, code)
            code = await accounts.email(other, address)
            assert code and await accounts.confirm(other, code)
            link = await accounts.issue(tg, "link")
            assert link and not await accounts.confirm(other, link)
            linked = await accounts.member(other)
            assert linked and linked.id == existing["id"]
            duplicate = Chat("telegram", randbits(52))
            assert await accounts.register(duplicate)
            source = await accounts.member(duplicate)
            assert source
            quote = await quotes.create(
                "https://example.org",
                "drom",
                source.id,
                enforce_daily_limit=True,
            )
            try:
                assert not await accounts.email(duplicate, address)
                merge = await accounts.email(duplicate, address, merge=True)
                assert merge and not await accounts.confirm(duplicate, merge)
                assert await accounts.merge(duplicate, merge)
                assert not await accounts.merge(duplicate, merge)
                assert await accounts.member(duplicate) == linked
                assert await quotes.owned_by(quote.id, linked.id)
                assert await quotes.get_daily_usage(linked.id) == 1
            finally:
                async with db.begin():
                    await db.execute(delete(QuoteOutbox).where(QuoteOutbox.quote_id == quote.id))
                    await db.execute(delete(QuoteRecord).where(QuoteRecord.id == quote.id))
                    await db.execute(delete(User).where(User.id == source.id))
            history = await accounts.recent(member.id)
            assert [(entry.action, entry.method) for entry in history] == [
                ("login", "telegram"),
                ("register", "telegram"),
            ]
            assert (await accounts.recent(linked.id))[0].action == "merge"
            added = await accounts.email(tg, f"{uuid4()}@example.org")
            assert added and await accounts.confirm(tg, added)
            assert await accounts.member(tg) == member
        finally:
            async with db.begin():
                await db.execute(delete(User).where(User.id.in_([member.id, existing["id"]])))
            await engine.dispose()
