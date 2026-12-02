"""Изолированная БД; SMTP/IMAP заменены локальными тестовыми объектами."""

import asyncio
import os
import sqlite3
from datetime import UTC, date, datetime
from decimal import Decimal
from email.message import EmailMessage
from types import SimpleNamespace
from uuid import uuid4

import asyncpg
import httpx
import pytest
from app.api.main import app
from app.infra.postgres import PostgresQuotes
from app.llm.leasing import MailKind
from app.mail.history import day_bounds, history
from app.mail.import_sqlite import import_state, read_snapshot
from app.mail.store import MailStore
from app.mail.worker import poll
from app.services.mailbox import IncomingMail, MailSettings, RetryableSendError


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


def sqlite_snapshot(path):
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE cursor (id INTEGER PRIMARY KEY, validity INTEGER, uid INTEGER);
            CREATE TABLE messages (message_id TEXT PRIMARY KEY, uid INTEGER, status TEXT);
            CREATE TABLE pending_outgoing (message_id TEXT PRIMARY KEY, uid INTEGER, validity INTEGER,
                message BLOB, state TEXT, attempts INTEGER, next_attempt REAL);
            CREATE TABLE pending_read_flags (validity INTEGER, uid INTEGER, PRIMARY KEY(validity,uid));
            CREATE TABLE pending_sent_copies (message_id TEXT PRIMARY KEY, message BLOB);
            INSERT INTO cursor VALUES(1,42,100);
            INSERT INTO messages VALUES('<queued@test>',99,'queued');
            INSERT INTO messages VALUES('<sending@test>',100,'queued');
        """)
        raw = prepared_mail()
        db.executemany(
            "INSERT INTO pending_outgoing VALUES(?,?,?,?,?,?,?)",
            [
                ("<queued@test>", 99, 42, raw, "queued", 2, 0),
                ("<sending@test>", 100, 42, raw, "sending", 0, 0),
            ],
        )
        db.execute("INSERT INTO pending_read_flags VALUES(42,98)")
        db.execute("INSERT INTO pending_sent_copies VALUES(?,?)", ("<sent@test>", raw))
    return read_snapshot(path)


async def test_import_preserves_and_claims_without_duplicate(tmp_path):
    url = os.getenv("TEST_AUTH_DATABASE_URL")
    if not url:
        pytest.skip("Требуется отдельная тестовая база PostgreSQL")
    pool = await asyncpg.create_pool(url)
    mailbox = f"{uuid4()}@example.test"
    try:
        await PostgresQuotes(pool).migrate()
        snapshot = sqlite_snapshot(tmp_path / "old.sqlite3")
        counts = await import_state(pool, mailbox, snapshot)
        assert counts == {"messages": 2, "outgoing": 2, "flags": 1, "copies": 1}
        with pytest.raises(RuntimeError, match="уже существует"):
            await import_state(pool, mailbox, snapshot)
        store = MailStore(pool, mailbox)
        assert await store.cursor() == (42, 100)
        async with pool.acquire() as c:
            rows = await c.fetch(
                "SELECT message_id,state,attempts,message FROM mail_pending_outgoing WHERE mailbox=$1 ORDER BY message_id",
                mailbox,
            )
            assert [(r["state"], r["attempts"], bytes(r["message"])) for r in rows] == [
                ("queued", 2, snapshot["outgoing"][0][3]),
                ("sending", 0, snapshot["outgoing"][1][3]),
            ]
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
        claims = await asyncio.gather(
            store.claim_outgoing("<queued@test>"), store.claim_outgoing("<queued@test>")
        )
        assert sum(claim is not None for claim in claims) == 1
        await store.retry_outgoing("<queued@test>", 3, 0)
        assert [row["message_id"] for row in await store.due_outgoing()] == ["<queued@test>"]
    finally:
        await pool.close()


async def test_import_rolls_back_invalid_state(tmp_path):
    url = os.getenv("TEST_AUTH_DATABASE_URL")
    if not url:
        pytest.skip("Требуется отдельная тестовая база PostgreSQL")
    pool = await asyncpg.create_pool(url)
    mailbox = f"{uuid4()}@example.test"
    try:
        await PostgresQuotes(pool).migrate()
        snapshot = sqlite_snapshot(tmp_path / "old.sqlite3")
        row = list(snapshot["outgoing"][0])
        row[4] = "invalid-state"
        snapshot["outgoing"][0] = tuple(row)
        with pytest.raises(asyncpg.CheckViolationError):
            await import_state(pool, mailbox, snapshot)
        async with pool.acquire() as c:
            assert not await c.fetchval(
                "SELECT EXISTS(SELECT 1 FROM mail_cursors WHERE mailbox=$1)", mailbox
            )
            assert not await c.fetchval(
                "SELECT EXISTS(SELECT 1 FROM mail_messages WHERE mailbox=$1)", mailbox
            )
    finally:
        await pool.close()


async def test_postgres_mail_flow_retries_and_history(monkeypatch):
    url = os.getenv("TEST_AUTH_DATABASE_URL")
    if not url:
        pytest.skip("Требуется отдельная тестовая база PostgreSQL")
    pool = await asyncpg.create_pool(url)
    address = f"{uuid4()}@example.test"
    try:
        await PostgresQuotes(pool).migrate()
        await import_state(
            pool,
            address,
            {"cursor": (42, 1), "messages": [], "outgoing": [], "flags": [], "copies": []},
        )
        store = MailStore(pool, address)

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
            return b"%PDF-test"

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
        result = await history(pool, address, date(2026, 3, 2), "Europe/Samara", 20, None)
        assert result["requests"] == result["sent"] == 1
        assert result["items"][0]["request_text"] == "Нужна Toyota"
        assert "предложение во вложении" in result["items"][0]["response_text"]
        assert result["items"][0]["response_has_pdf"] is True
        assert (await history(pool, address, date(2026, 3, 1), "Europe/Samara", 20, None))[
            "requests"
        ] == 0
    finally:
        await pool.close()


def test_day_bounds_respects_dst():
    start, end = day_bounds(date(2026, 3, 29), "Europe/Berlin")
    assert (end - start).total_seconds() == 23 * 3600
    with pytest.raises(ValueError):
        day_bounds(date(2026, 1, 1), "Not/A_Timezone")


async def test_history_api_requires_admin(monkeypatch):
    url = os.getenv("TEST_AUTH_DATABASE_URL")
    if not url:
        pytest.skip("Требуется отдельная тестовая база PostgreSQL")
    pool = await asyncpg.create_pool(url)
    address = f"{uuid4()}@example.test"
    try:
        await PostgresQuotes(pool).migrate()
        await import_state(
            pool,
            address,
            {"cursor": (42, 1), "messages": [], "outgoing": [], "flags": [], "copies": []},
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
                    return {"id": uuid4(), "email": "boss@example.test"}
                if session == "user":
                    return {"id": uuid4(), "email": "user@example.test"}
                return None

        monkeypatch.setattr(app.state, "auth", Auth(), raising=False)
        monkeypatch.setattr(app.state, "repo", SimpleNamespace(pool=pool), raising=False)
        monkeypatch.setattr(
            "app.api.dependencies.get_settings",
            lambda: SimpleNamespace(mail_admin_emails="boss@example.test"),
        )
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
        await pool.close()


async def test_uncertain_smtp_is_never_retried(monkeypatch):
    url = os.getenv("TEST_AUTH_DATABASE_URL")
    if not url:
        pytest.skip("Требуется отдельная тестовая база PostgreSQL")
    pool = await asyncpg.create_pool(url)
    address = f"{uuid4()}@example.test"
    try:
        await PostgresQuotes(pool).migrate()
        await import_state(
            pool,
            address,
            {"cursor": (42, 1), "messages": [], "outgoing": [], "flags": [], "copies": []},
        )
        store = MailStore(pool, address)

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
        await pool.close()


async def test_cli_migrates_sqlite_without_modifying_it(tmp_path):
    import subprocess
    import sys

    url = os.getenv("TEST_AUTH_DATABASE_URL")
    if not url:
        pytest.skip("Требуется отдельная тестовая база PostgreSQL")
    path = tmp_path / "old.sqlite3"
    sqlite_snapshot(path)
    before = path.read_bytes()
    address = f"{uuid4()}@example.test"
    env = os.environ | {"QUOTE_DATABASE_URL": url, "MAIL_ADDRESS": address, "PYTHONPATH": "backend"}
    result = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "app.mail.import_sqlite", "--path", str(path)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert path.read_bytes() == before
    result_again = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "app.mail.import_sqlite", "--path", str(path)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result_again.returncode != 0 and "уже существует" in result_again.stderr
    assert path.read_bytes() == before
