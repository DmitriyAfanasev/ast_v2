from datetime import UTC, date, datetime
from uuid import uuid4

import pytest
from app.domain.errors import InvalidInput
from app.infra.models import (
    MailMessage,
)
from app.mail.history import history
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from support.mail import DB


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
