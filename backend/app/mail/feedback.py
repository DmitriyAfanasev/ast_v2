"""Правила планирования обратной связи по отправленному КП."""

import asyncio
import logging
from datetime import UTC, datetime, time, timedelta
from email import policy
from zoneinfo import ZoneInfo

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.infra.models import MailFeedback, MailMessage, MailPendingSentCopy
from app.services.mailbox import IncomingMail, Mailbox, RetryableSendError

SAMARA = ZoneInfo("Europe/Samara")
FEEDBACK_TIME = time(16, 30)
log = logging.getLogger(__name__)
FEEDBACK_TEXT = (
    "Здравствуйте!\n\n"
    "Ранее мы направили вам коммерческое предложение. Подскажите, пожалуйста, "
    "удалось ли вам его посмотреть? Будем признательны за обратную связь: "
    "насколько предложение вам подходит и что сообщил клиент.\n\n"
    "Будем ждать вашего ответа."
)


def feedback_due_at(sent_at: datetime) -> datetime:
    """Возвращает срок по Самаре: не раньше 16:30 и часа после отправки КП.

    Принимает только дату с часовым поясом; срок может наступить на следующий день.
    """
    if sent_at.utcoffset() is None:
        raise ValueError("Время отправки КП должно содержать часовой пояс")
    local = sent_at.astimezone(SAMARA)
    target = datetime.combine(local.date(), FEEDBACK_TIME, tzinfo=SAMARA)
    return max(target, local + timedelta(hours=1))


async def recover_feedback(session: AsyncSession, mailbox: str) -> None:
    """Оставляет прерванные попытки для ручной проверки, исключая повтор SMTP."""
    async with session.begin():
        recovered = await session.scalars(
            update(MailFeedback)
            .where(
                MailFeedback.mailbox == mailbox,
                MailFeedback.state == "sending",
            )
            .values(state="unknown", updated_at=datetime.now(UTC))
            .returning(MailFeedback.request_id),
        )
        count = len(recovered.all())
        if count:
            log.error("Не подтверждена отправка запросов обратной связи: %s", count)


async def send_feedback(session: AsyncSession, mailbox: Mailbox, address: str) -> None:
    """Отправляет созревшие запросы; неизвестный результат оставляет для проверки."""
    while True:
        async with session.begin():
            row = (
                await session.execute(
                    select(MailFeedback, MailMessage)
                    .join(
                        MailMessage,
                        (MailMessage.mailbox == MailFeedback.mailbox)
                        & (MailMessage.message_id == MailFeedback.request_id),
                    )
                    .where(
                        MailFeedback.mailbox == address,
                        MailFeedback.state == "pending",
                        MailFeedback.due_at <= datetime.now(UTC),
                    )
                    .order_by(MailFeedback.due_at)
                    .limit(1)
                    .with_for_update(of=MailFeedback),
                )
            ).first()
            if row is None:
                return
            feedback, original = row
            if not original.sender:
                feedback.state = "unknown"
                log.error("Не указан адрес получателя запроса обратной связи")
                continue
            outgoing = mailbox.build_reply(
                IncomingMail(
                    uid=original.uid,
                    sender=original.sender,
                    subject=original.subject or "",
                    message_id=feedback.offer_id,
                    text="",
                    references=feedback.request_id,
                ),
                FEEDBACK_TEXT,
            )
            raw = outgoing.as_bytes(policy=policy.SMTP)
            followup_id = str(outgoing["Message-ID"])
            request_id = feedback.request_id
            feedback.followup_id = followup_id
            feedback.message = raw
            feedback.state = "sending"
            feedback.updated_at = datetime.now(UTC)
        try:
            await asyncio.to_thread(mailbox.send_prepared, outgoing)
        except RetryableSendError:
            async with session.begin():
                await session.execute(
                    update(MailFeedback)
                    .where(
                        MailFeedback.mailbox == address,
                        MailFeedback.request_id == request_id,
                        MailFeedback.state == "sending",
                    )
                    .values(state="pending", due_at=datetime.now(UTC) + timedelta(minutes=5))
                )
            log.warning("Не удалось подключиться к SMTP для запроса обратной связи")
            return
        except Exception:
            async with session.begin():
                await session.execute(
                    update(MailFeedback)
                    .where(
                        MailFeedback.mailbox == address,
                        MailFeedback.request_id == request_id,
                        MailFeedback.state == "sending",
                    )
                    .values(state="unknown", updated_at=datetime.now(UTC))
                )
            log.exception("Отправка запроса обратной связи не подтверждена")
            continue
        async with session.begin():
            await session.execute(
                update(MailFeedback)
                .where(
                    MailFeedback.mailbox == address,
                    MailFeedback.request_id == request_id,
                    MailFeedback.state == "sending",
                )
                .values(state="sent", updated_at=datetime.now(UTC))
            )
            await session.execute(
                insert(MailPendingSentCopy)
                .values(
                    mailbox=address,
                    message_id=followup_id,
                    message=raw,
                )
                .on_conflict_do_nothing()
            )
