"""Изолированная БД; SMTP/IMAP заменены локальными тестовыми объектами."""

import asyncio
import os
from datetime import UTC, date, datetime
from decimal import Decimal
from email.message import EmailMessage
from types import SimpleNamespace
from uuid import uuid4

import asyncpg
import httpx
import pytest
from app.api.main import app
from app.infra.database import engine_from_pool
from app.llm.leasing import MailKind
from app.mail.history import day_bounds, history
from app.mail.store import MailStore
from app.mail.worker import poll
from app.services.leasing_workflow import PreparedOffer
from app.services.mailbox import IncomingMail, MailSettings, RetryableSendError
from sqlalchemy.ext.asyncio import async_sessionmaker


def prepared_mail() -> bytes:
    message = EmailMessage()
    message["From"] = "ast@example.test"
    message["To"] = "customer@example.test"
    message["Message-ID"] = "<reply@example.test>"
    message.set_content("Тестовый ответ")
    message.add_attachment(
        b"%PDF-test", maintype="application", subtype="pdf", filename="offer.pdf"
    )
    return message.as_bytes()




async def test_new_mailbox_initialization_and_outgoing_recovery():
    url = os.getenv("TEST_AUTH_DATABASE_URL")
    if not url:
        pytest.skip("Требуется отдельная тестовая база PostgreSQL")
    pool = await asyncpg.create_pool(url)
    engine = engine_from_pool(pool)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    session = sessions()
    mailbox = f"{uuid4()}@example.test"
    try:
        store = MailStore(session, mailbox)
        await store.ensure_cursor()
        assert await store.cursor() == (None, None)
        class ExistingMailbox:
            def latest_uid(self):
                return 42, 100

        await poll(store, ExistingMailbox(), Decimal(".22"), Decimal(0))
        await store.ensure_cursor()
        assert await store.cursor() == (42, 100)
        raw = prepared_mail()
        async with pool.acquire() as c:
            for message_id, uid, state in (
                ("<queued@test>", 99, "queued"),
                ("<sending@test>", 100, "sending"),
            ):
                await c.execute(
                    "INSERT INTO mail_messages(mailbox,message_id,uid,status) VALUES($1,$2,$3,'queued')",
                    mailbox,
                    message_id,
                    uid,
                )
                await c.execute(
                    "INSERT INTO mail_pending_outgoing(mailbox,message_id,uid,validity,message,state) VALUES($1,$2,$3,42,$4,$5)",
                    mailbox,
                    message_id,
                    uid,
                    raw,
                    state,
                )
        await store.recover_sending()
        async with pool.acquire() as c:
            assert (
                await c.fetchval(
                    "SELECT state FROM mail_pending_outgoing WHERE mailbox=$1 AND message_id='<sending@test>'",
                    mailbox,
                )
                == "unknown"
            )
            assert (
                await c.fetchval(
                    "SELECT status FROM mail_messages WHERE mailbox=$1 AND message_id='<sending@test>'",
                    mailbox,
                )
                == "failed_or_delivery_unknown"
            )
        async with sessions() as other_session:
            other_store = MailStore(other_session, mailbox)
            claims = await asyncio.gather(
                store.claim_outgoing("<queued@test>"), other_store.claim_outgoing("<queued@test>")
            )
        assert sum(claim is not None for claim in claims) == 1
        await store.retry_outgoing("<queued@test>", 3, 0)
        assert [row["message_id"] for row in await store.due_outgoing()] == ["<queued@test>"]
    finally:
        await session.close()
        await engine.dispose()
        await pool.close()


async def test_postgres_mail_flow_retries_and_history(monkeypatch):
    url = os.getenv("TEST_AUTH_DATABASE_URL")
    if not url:
        pytest.skip("Требуется отдельная тестовая база PostgreSQL")
    pool = await asyncpg.create_pool(url)
    engine = engine_from_pool(pool)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    session = sessions()
    address = f"{uuid4()}@example.test"
    try:
        async with pool.acquire() as connection:
            await connection.execute(
                "INSERT INTO mail_cursors(mailbox,validity,uid) VALUES($1,42,1)", address
            )
        store = MailStore(session, address)

        class FakeMailbox:
            settings = MailSettings(address, "fake")

            def __init__(self):
                self.sends = []
                self.archives = 0
                self.marks = 0

            def read_after(self, uid):
                item = IncomingMail(
                    2,
                    "sender@example.test",
                    "Заявка",
                    "<request@test>",
                    "Нужна Toyota",
                    received_at=datetime(2026, 3, 1, 20, 10, tzinfo=UTC),
                )
                return 42, [item] if uid < 2 else []

            def send_prepared(self, outgoing):
                self.sends.append(outgoing.as_bytes())
                if len(self.sends) == 1:
                    raise RetryableSendError("before submission")

            def archive_sent(self, outgoing):
                self.archives += 1
                if self.archives == 1:
                    raise OSError("temporary archive failure")

            def mark_read(self, uid, validity):
                self.marks += 1
                if self.marks == 1:
                    raise OSError("temporary flag failure")

        async def classify(*args):
            return MailKind.REQUEST

        async def offer(*args):
            return PreparedOffer(pdf=b"%PDF-test", listing_url="https://example.com/listing")

        monkeypatch.setattr("app.mail.worker.classify_mail", classify)
        monkeypatch.setattr("app.mail.worker.prepare_offer", offer)
        monkeypatch.setattr("app.mail.worker.leasing_client", lambda settings: None)
        mailbox = FakeMailbox()
        await poll(store, mailbox, Decimal(".22"), Decimal(0))
        assert len(mailbox.sends) == 1
        async with pool.acquire() as c:
            assert (
                await c.fetchval(
                    "SELECT state FROM mail_pending_outgoing WHERE mailbox=$1", address
                )
                == "queued"
            )
            await c.execute(
                "UPDATE mail_pending_outgoing SET next_attempt=now() WHERE mailbox=$1", address
            )
        await poll(store, mailbox, Decimal(".22"), Decimal(0))
        await poll(store, mailbox, Decimal(".22"), Decimal(0))
        assert len(mailbox.sends) == 2 and mailbox.sends[0] == mailbox.sends[1]
        assert mailbox.archives == 2 and mailbox.marks == 2
        async with pool.acquire() as c:
            assert (
                await c.fetchval("SELECT status FROM mail_messages WHERE mailbox=$1", address)
                == "sent"
            )
            assert (
                await c.fetchval(
                    "SELECT count(*) FROM mail_pending_outgoing WHERE mailbox=$1", address
                )
                == 0
            )
            assert (
                await c.fetchval(
                    "SELECT count(*) FROM mail_pending_read_flags WHERE mailbox=$1", address
                )
                == 0
            )
            assert (
                await c.fetchval(
                    "SELECT count(*) FROM mail_pending_sent_copies WHERE mailbox=$1", address
                )
                == 0
            )
        async with sessions() as read_session:
            result = await history(read_session, address, date(2026, 3, 2), "Europe/Samara", 20, None)
        assert result["requests"] == result["sent"] == 1
        assert result["items"][0]["request_text"] == "Нужна Toyota"
        assert "предложение во вложении" in result["items"][0]["response_text"]
        assert result["items"][0]["response_has_pdf"] is True
        assert result["items"][0]["listing_url"] == "https://example.com/listing"
        async with sessions() as read_session:
            assert (await history(read_session, address, date(2026, 3, 1), "Europe/Samara", 20, None))[
                "requests"
            ] == 0
    finally:
        await session.close()
        await engine.dispose()
        await pool.close()


def test_day_bounds_respects_dst():
    start, end = day_bounds(date(2026, 3, 29), "Europe/Berlin")
    assert (end - start).total_seconds() == 23 * 3600
    with pytest.raises(ValueError):
        day_bounds(date(2026, 1, 1), "Not/A_Timezone")


async def test_history_api_requires_admin(monkeypatch, dishka_overrides):
    url = os.getenv("TEST_AUTH_DATABASE_URL")
    if not url:
        pytest.skip("Требуется отдельная тестовая база PostgreSQL")
    pool = await asyncpg.create_pool(url)
    engine = engine_from_pool(pool)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    session = sessions()
    address = f"{uuid4()}@example.test"
    try:
        async with pool.acquire() as connection:
            await connection.execute(
                "INSERT INTO mail_cursors(mailbox,validity,uid) VALUES($1,42,1)", address
            )
        async with pool.acquire() as c:
            await c.execute(
                """INSERT INTO mail_messages
                (mailbox,message_id,uid,status,category,sender,subject,request_text,response_text,response_has_pdf,response_pdf,received_at,received_at_source)
                VALUES ($1,'<mail@test>',2,'sent','request','client@example.test','Заявка','Нужна машина','Ответ',true,$2,$3,'imap')""",
                address,
                b"%PDF-test",
                datetime(2026, 3, 1, 20, 10, tzinfo=UTC),
            )
            await c.execute(
                "INSERT INTO mail_messages(mailbox,message_id,uid,status) VALUES($1,'<legacy@test>',1,'sent')",
                address,
            )
            await c.execute(
                "INSERT INTO mail_messages(mailbox,message_id,uid,status,category) VALUES($1,'<other@test>',3,'ignored_other','other')",
                address,
            )

        class Auth:
            async def get_user(self, session):
                if session == "admin":
                    return {
                        "id": uuid4(),
                        "email": "boss@example.test",
                        "permissions": ["mail.history.read"],
                    }
                if session == "user":
                    return {"id": uuid4(), "email": "user@example.test"}
                return None

        from app.infra.auth import AuthStore

        dishka_overrides({AuthStore: Auth()}, sessions=sessions)
        monkeypatch.setattr(
            "app.api.routers.mail.get_settings", lambda: SimpleNamespace(mail_address=address)
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            assert (await client.get("/api/mail/requests")).status_code == 401
            client.cookies.set("ast_session", "user")
            assert (await client.get("/api/mail/requests")).status_code == 403
            assert (
                await client.get("/api/mail/attachment", params={"message_id": "<mail@test>"})
            ).status_code == 403
            client.cookies.set("ast_session", "admin")
            result = await client.get("/api/mail/requests?day=2026-03-02&tz=Europe/Samara")
            assert result.status_code == 200 and result.json()["requests"] == 1
            assert result.headers["cache-control"] == "no-store"
            assert result.json()["items"][0]["request_text"] == "Нужна машина"
            attachment = await client.get(
                "/api/mail/attachment", params={"message_id": "<mail@test>"}
            )
            assert attachment.status_code == 200 and attachment.content == b"%PDF-test"
            assert attachment.headers["cache-control"] == "no-store"
            page = (await client.get("/api/mail/requests?limit=1")).json()
            assert page["total"] == 2 and page["next_cursor"] == "<mail@test>"
            older = (
                await client.get(
                    "/api/mail/requests", params={"limit": 1, "before": page["next_cursor"]}
                )
            ).json()
            assert (
                older["items"][0]["message_id"] == "<legacy@test>" and older["next_cursor"] is None
            )
            assert (await client.get("/api/mail/requests?tz=bad/zone")).status_code == 422
    finally:
        await session.close()
        await engine.dispose()
        await pool.close()


async def test_uncertain_smtp_is_never_retried(monkeypatch):
    url = os.getenv("TEST_AUTH_DATABASE_URL")
    if not url:
        pytest.skip("Требуется отдельная тестовая база PostgreSQL")
    pool = await asyncpg.create_pool(url)
    engine = engine_from_pool(pool)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    session = sessions()
    address = f"{uuid4()}@example.test"
    try:
        async with pool.acquire() as connection:
            await connection.execute(
                "INSERT INTO mail_cursors(mailbox,validity,uid) VALUES($1,42,1)", address
            )
        store = MailStore(session, address)

        class FakeMailbox:
            settings = MailSettings(address, "fake")
            sends = 0

            def read_after(self, uid):
                return 42, [
                    IncomingMail(
                        2, "sender@example.test", "Заявка", "<uncertain@test>", "Нужна Toyota"
                    )
                ] if uid < 2 else []

            def send_prepared(self, outgoing):
                self.sends += 1
                raise OSError("SMTP connection lost after submission")

        async def classify(*args):
            return MailKind.REQUEST

        async def offer(*args):
            return None

        monkeypatch.setattr("app.mail.worker.classify_mail", classify)
        monkeypatch.setattr("app.mail.worker.prepare_offer", offer)
        monkeypatch.setattr("app.mail.worker.leasing_client", lambda settings: None)
        mailbox = FakeMailbox()
        await poll(store, mailbox, Decimal(".22"), Decimal(0))
        await poll(store, mailbox, Decimal(".22"), Decimal(0))
        assert mailbox.sends == 1
        async with pool.acquire() as c:
            assert (
                await c.fetchval(
                    "SELECT state FROM mail_pending_outgoing WHERE mailbox=$1", address
                )
                == "unknown"
            )
            assert (
                await c.fetchval("SELECT status FROM mail_messages WHERE mailbox=$1", address)
                == "failed_or_delivery_unknown"
            )
    finally:
        await session.close()
        await engine.dispose()
        await pool.close()


@pytest.mark.parametrize("kind", [MailKind.OTHER, MailKind.UNCERTAIN])
async def test_non_request_does_not_send_or_create_offer(monkeypatch, kind):
    url = os.getenv("TEST_AUTH_DATABASE_URL")
    if not url:
        pytest.skip("Требуется отдельная тестовая база PostgreSQL")
    pool = await asyncpg.create_pool(url)
    engine = engine_from_pool(pool)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    session = sessions()
    address = f"{uuid4()}@example.test"
    try:
        store = MailStore(session, address)
        await store.ensure_cursor()
        await store.initialize_cursor(42, 1)

        class Mailbox:
            settings = MailSettings(address, "fake")

            def read_after(self, uid):
                return 42, [IncomingMail(2, "sender@example.test", "News", "<x@y>", "Hello")]

            def mark_read(self, uid, validity):
                pass

            def send_prepared(self, outgoing):
                pytest.fail("Письмо не должно отправляться")

        async def classify(*args):
            return kind

        async def offer(*args):
            pytest.fail("Поиск не должен запускаться")

        monkeypatch.setattr("app.mail.worker.classify_mail", classify)
        monkeypatch.setattr("app.mail.worker.prepare_offer", offer)
        monkeypatch.setattr("app.mail.worker.leasing_client", lambda settings: None)
        await poll(store, Mailbox(), Decimal(".22"), Decimal(0))
        expected = "ignored_other" if kind == MailKind.OTHER else "classification_uncertain"
        assert await store.get_status("<x@y>") == expected
        assert await store.cursor() == (42, 2)
        assert not await store.due_outgoing()
    finally:
        await session.close()
        await engine.dispose()
        await pool.close()
