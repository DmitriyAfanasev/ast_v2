"""Правила планирования обратной связи по отправленному КП."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from email import policy

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.infra.models import MailFeedback, MailMessage, MailPendingSentCopy
from app.mail.followups import FollowupSender
from app.services.mailbox import IncomingMail, Mailbox, RetryableSendError

log = logging.getLogger(__name__)
FEEDBACK_TEXT = (
    "Здравствуйте!\n\n"
    "Ранее мы направили вам коммерческое предложение. Подскажите, пожалуйста, "
    "удалось ли вам его посмотреть? Будем признательны за обратную связь: "
    "насколько предложение вам подходит и что сообщил клиент.\n\n"
    "Будем ждать вашего ответа."
)


async def recover_feedback(session: AsyncSession, mailbox: str) -> None:
    """Оставляет прерванные попытки для ручной проверки, исключая повтор SMTP.

    :param session: Сессия базы данных для текущей операции.
    :param mailbox: Почтовый ящик для операции.
    """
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


async def send_feedback(
    session: AsyncSession,
    mailbox: Mailbox,
    address: str,
    followups: FollowupSender | None = None,
) -> None:
    """Разрешает звонки и проверяет очередь касаний после сверки IMAP.

    :param session: Сессия базы данных для текущей операции.
    :param mailbox: Почтовый ящик для операции.
    :param address: Адрес для проверки.
    :param followups: Отправитель повторных писем или None для отключения отправки.
    """
    async with session.begin():
        await session.execute(
            update(MailFeedback)
            .where(
                MailFeedback.mailbox == address,
                MailFeedback.state == "call_pending",
                MailFeedback.due_at <= func.now(),
            )
            .values(state="call_ready", updated_at=func.now()),
        )
    if followups is not None:
        await followups.run()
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
