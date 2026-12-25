"""Планирование и доставка уведомлений под блокировкой почтового воркера."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.infra.models import MailFeedback, MailMessage, TelegramOutbox
from app.infra.telegram import TelegramBot, TelegramDocumentRejected, TelegramUnavailable
from app.mail.reports import ReportRow, daily_report

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class TelegramReports:
    """Обслуживает очередь одного ящика и одного внутреннего чата."""

    sessions: async_sessionmaker[AsyncSession]
    bot: TelegramBot
    mailbox: str
    chat: str
    report_time: time
    timezone: str

    async def schedule(self, now: datetime) -> None:
        """Фиксирует срез на момент запуска один раз за местную дату, включая поздние заявки."""
        if now.time() < self.report_time:
            return
        day = now.date()
        start = datetime.combine(day, time.min, tzinfo=now.tzinfo)
        q = TelegramOutbox
        async with self.sessions.begin() as session:
            previous = (
                await session.execute(
                    select(q.report_day, q.created_at)
                    .where(
                        q.mailbox == self.mailbox,
                        q.chat_id == self.chat,
                        q.report_day.in_([day, day - timedelta(days=1)]),
                    )
                    .order_by(q.report_day.desc())
                    .limit(1),
                )
            ).first()
            if previous:
                if previous.report_day == day:
                    return
                start = previous.created_at
            m = MailMessage
            records = await session.execute(
                select(
                    m.uid,
                    m.subject,
                    m.status,
                    m.offer_vehicle,
                    m.offer_price_rub,
                    m.listing_url,
                    m.received_at,
                    m.search_summary,
                    m.listing_price_rub,
                    m.listing_city,
                )
                .where(
                    m.mailbox == self.mailbox,
                    m.category == "request",
                    m.received_at >= start,
                    m.received_at < now,
                )
                .order_by(m.received_at, m.uid),
            )
            rows = [
                ReportRow(
                    record.uid,
                    record.subject,
                    record.status,
                    record.offer_vehicle,
                    record.offer_price_rub,
                    record.listing_url,
                    record.received_at,
                    search_summary=record.search_summary,
                    listing_price_rub=record.listing_price_rub,
                    listing_city=record.listing_city,
                )
                for record in records
            ]
            await session.execute(
                insert(q)
                .values(
                    mailbox=self.mailbox,
                    chat_id=self.chat,
                    report_day=day,
                    created_at=now,
                    parts=daily_report(rows, now),
                )
                .on_conflict_do_nothing(),
            )
            log.info("Сводка Telegram за %s поставлена в очередь, заявок %s", day, len(rows))

    async def _send_part(self, session: AsyncSession, entry: TelegramOutbox) -> int | None:
        """Прикладывает сохранённое КП только к первой части уведомления своего ящика."""
        assert entry.parts
        text = entry.parts[0]
        if entry.pdf_message_id is not None:
            pdf = await session.scalar(
                select(MailMessage.response_pdf).where(
                    MailMessage.mailbox == entry.mailbox,
                    MailMessage.message_id == entry.pdf_message_id,
                ),
            )
            if pdf:
                try:
                    return await self.bot.send(self.chat, text, pdf=pdf)
                except TelegramDocumentRejected:
                    log.warning("Telegram отклонил PDF уведомления %s", entry.id)
            else:
                log.warning("Нет PDF в истории для уведомления %s", entry.id)
            text += "\nНе удалось прикрепить PDF."
        reply_to = None
        if entry.reply_to_request_id:
            reply_to = await session.scalar(
                select(MailFeedback.telegram_message_id).where(
                    MailFeedback.mailbox == entry.mailbox,
                    MailFeedback.request_id == entry.reply_to_request_id,
                )
            )
        return await self.bot.send(
            self.chat,
            text,
            rich=entry.report_day is not None,
            reply_to=reply_to,
        )

    async def deliver(self, now: datetime) -> int:
        """Отправляет одну часть и возвращает паузу до следующей попытки в секундах."""
        q = TelegramOutbox
        async with self.sessions.begin() as session:
            entry = await session.scalar(
                select(q)
                .where(
                    q.mailbox == self.mailbox,
                    q.chat_id == self.chat,
                    q.parts.is_not(None),
                    q.next_attempt <= now,
                )
                .order_by(q.next_attempt, q.id)
                .limit(1)
                .with_for_update(skip_locked=True),
            )
            if entry is None or not entry.parts:
                return 5
            if entry.reply_to_request_id:
                parent = await session.scalar(
                    select(q.id)
                    .where(
                        q.mailbox == entry.mailbox,
                        q.chat_id == entry.chat_id,
                        q.pdf_message_id == entry.reply_to_request_id,
                        q.parts.is_not(None),
                    )
                    .limit(1)
                )
                if parent is not None:
                    entry.next_attempt = now + timedelta(seconds=15)
                    return 4
            try:
                sent_id = await self._send_part(session, entry)
            except TelegramUnavailable as error:
                entry.next_attempt = now + timedelta(seconds=error.retry_after)
                log.warning(
                    "Telegram не подтвердил сообщение %s, повтор через %s с",
                    entry.id,
                    error.retry_after,
                )
                return min(60, error.retry_after)
            if entry.pdf_message_id and sent_id is not None:
                await session.execute(
                    update(MailFeedback)
                    .where(
                        MailFeedback.mailbox == entry.mailbox,
                        MailFeedback.request_id == entry.pdf_message_id,
                    )
                    .values(telegram_message_id=sent_id)
                )
            if len(entry.parts) > 1:
                entry.parts = entry.parts[1:]
                entry.pdf_message_id = None
            elif entry.report_day:
                entry.parts = None
            else:
                await session.delete(entry)
            log.info("Отправлено сообщение Telegram %s", entry.id)
            return 4

    async def run(self) -> None:
        """Обрабатывает уведомления независимо от долгого поиска и сбоев почтового ящика."""
        if not self.chat:
            return
        try:
            zone = ZoneInfo(self.timezone)
        except (ValueError, ZoneInfoNotFoundError):
            log.error("Неизвестный часовой пояс отчётов Telegram, сводка отключена")
            zone = None
        scheduled = None
        while True:
            now = datetime.now(zone) if zone else datetime.now().astimezone()
            delay = 30
            try:
                if zone and now.time() >= self.report_time and scheduled != now.date():
                    await self.schedule(now)
                    scheduled = now.date()
                delay = await self.deliver(now)
            except Exception:
                log.exception("Сбой обработки очереди Telegram, повтор через %s с", delay)
            await asyncio.sleep(delay)
