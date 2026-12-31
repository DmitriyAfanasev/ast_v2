"""Резервирование и доставка утреннего списка из проверенных входящим воркером заявок."""

import logging
from dataclasses import dataclass
from datetime import datetime, time

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.calls import WorkHours
from app.domain.followups import SAMARA, FollowupPolicy
from app.domain.mail_thread import EmailSearchRequest
from app.infra.models import MailCursor, MailFeedback, MailMessage
from app.infra.telegram import (
    TelegramBot,
    TelegramSubmissionUnknown,
    TelegramUnavailable,
    telegram_target,
)
from app.mail.call_list import CallItem, CallPage, call_page

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class TelegramCallList:
    """Доставляет по одной странице в текущую рабочую группу после полной проверки входящих.

    :ivar sessions: Фабрика сессий базы данных.
    :ivar bot: Клиент Telegram Bot API.
    :ivar policy: Правила повторных обращений.
    :ivar chat: Адрес чата уведомлений.
    :ivar hours: Рабочий календарь.
    """

    sessions: async_sessionmaker[AsyncSession]
    bot: TelegramBot
    policy: FollowupPolicy
    chat: str
    hours: WorkHours

    async def deliver(self, now: datetime) -> bool:
        """Не повторяет отправку при потере подтверждения или остановке после резерва.

        :param now: Момент, относительно которого выполняется проверка.
        :returns: True, если доставка завершена.
        """
        local = now.astimezone(SAMARA)
        if local.hour != 9 or not self.hours.is_workday(local.date()):
            return False
        page = await self._reserve(local)
        if not page:
            return False
        try:
            mid = await self.bot.send(self.chat, page.text)
        except TelegramSubmissionUnknown:
            mid = None
        except TelegramUnavailable:
            await self._finish(page, "list_ready")
            raise
        if mid is None:
            log.error("Не подтверждён список звонков за %s, повтор отключён", local.date())
            return True
        await self._finish(page, "listed")
        log.info("Список звонков Telegram %s, заявок %s", mid, len(page.requests))
        return True

    async def _reserve(self, now: datetime) -> CallPage | None:
        """Под блокировкой исключает ответы и остановки между опросом IMAP и отправкой.

        :param now: Момент, относительно которого выполняется проверка.
        :returns: Страница напоминаний о звонках, если есть, иначе None.
        """
        if not self.policy.since:
            return None
        f, m, c = MailFeedback, MailMessage, MailCursor
        query = (
            select(
                f.request_id, f.first_at, f.telegram_message_id, m.uid, m.offer_vehicle,
                m.sender, m.subject, m.request_text,
            )
            .join(m, (m.mailbox == f.mailbox) & (m.message_id == f.request_id))
            .join(c, (c.mailbox == m.mailbox) & (c.validity == m.validity))
            .where(
                f.mailbox == self.policy.mailbox,
                f.call_chat == self.chat,
                f.state == "list_ready",
                f.due_at <= now,
                f.updated_at >= datetime.combine(now.date(), time(9), SAMARA),
                f.first_at.is_not(None),
                f.first_id.is_not(None),
                f.stop_reason.is_(None),
                f.response_id.is_(None),
                f.answer_at.is_(None),
                f.replacement_at.is_(None),
                f.followup_error.is_(None),
                m.sent_at >= datetime.combine(self.policy.since, time.min, SAMARA),
                m.status == "sent",
                m.category == "request",
                m.response_has_pdf.is_(True),
            )
            .order_by(f.first_at, m.uid)
            .with_for_update(of=f)
        )
        target = telegram_target(self.chat)
        async with self.sessions.begin() as session:
            items = []
            for row in await session.execute(query):
                request = EmailSearchRequest(row.subject or "", row.request_text or "")
                if not (email := self.policy.recipient(row.sender or "", request)):
                    continue
                items.append(
                    CallItem(
                        row.request_id,
                        row.uid,
                        row.offer_vehicle or "КП",
                        email,
                        request.manager_phone(email),
                        row.first_at,
                        target.message_link(row.telegram_message_id) if row.telegram_message_id else None,
                    ),
                )
            page = call_page(items, now)
            if page:
                await session.execute(
                    update(f)
                    .where(
                        f.mailbox == self.policy.mailbox,
                        f.request_id.in_(page.requests),
                    )
                    .values(
                        state="list_sending",
                        followup_error="Не подтверждена публикация списка звонков",
                        error_at=now,
                    ),
                )
            return page

    async def _finish(self, page: CallPage, state: str) -> None:
        """Снимает резерв после подтверждения или однозначного отказа без отмены ответа.

        :param page: Страница для обработки.
        :param state: Текущее состояние операции.
        """
        f = MailFeedback
        async with self.sessions.begin() as session:
            await session.execute(
                update(f)
                .where(
                    f.mailbox == self.policy.mailbox,
                    f.request_id.in_(page.requests),
                    f.state == "list_sending",
                )
                .values(state=state, followup_error=None, error_at=None),
            )
