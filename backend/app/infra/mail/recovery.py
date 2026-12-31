"""Восстановление прерванных операций."""

from dataclasses import dataclass

from sqlalchemy import func, update

from app.infra.mail.context import (
    DELIVERY_UNKNOWN,
    SENT_CHECK_DELAY,
    MailContext,
    finish_timing,
)
from app.infra.models import (
    MailMessage,
    MailPendingOutgoing,
)


@dataclass(frozen=True)
class MailRecoveryRepository:
    """Восстановление прерванных операций.

    :ivar context: Сессия и настройки обработки почты.
    """

    context: MailContext

    async def recover_processing(self, validity: int) -> None:
        """Возвращает прерванные заявки в очередь или помечает требующими проверки.

        :param validity: Поколение ящика IMAP (UIDVALIDITY).
        """
        async with self.context.session.begin():
            interrupted = (
                MailMessage.mailbox == self.context.mailbox,
                MailMessage.status == "processing",
            )
            await self.context.session.execute(
                update(MailMessage)
                .where(
                    *interrupted,
                    MailMessage.validity == validity,
                    MailMessage.incoming_references.is_not(None),
                )
                .values(
                    status="pending_processing",
                    processing_claim=None,
                    processing_stage=None,
                    search_providers=None,
                    search_results=None,
                    processing_started_at=None,
                    processing_finished_at=None,
                    search_started_at=None,
                    search_finished_at=None,
                    updated_at=func.now(),
                )
            )
            await self.context.session.execute(
                update(MailMessage)
                .where(*interrupted)
                .values(
                    status="failed_or_delivery_unknown",
                    processing_claim=None,
                    processing_error="Обработка письма прервана. Требуется ручная проверка.",
                    updated_at=func.now(),
                    **finish_timing(),
                )
            )

    async def recover_sending(self) -> None:
        """Помечает прерванные отправки как результаты с неизвестным статусом."""
        async with self.context.session.begin():
            ids = (
                await self.context.session.scalars(
                    update(MailPendingOutgoing)
                    .where(
                        MailPendingOutgoing.mailbox == self.context.mailbox,
                        MailPendingOutgoing.state == "sending",
                    )
                    .values(state="unknown", next_attempt=func.now() + SENT_CHECK_DELAY)
                    .returning(MailPendingOutgoing.message_id)
                )
            ).all()
            if ids:
                await self.context.session.execute(
                    update(MailMessage)
                    .where(
                        MailMessage.mailbox == self.context.mailbox, MailMessage.message_id.in_(ids)
                    )
                    .values(
                        status="failed_or_delivery_unknown",
                        processing_error=DELIVERY_UNKNOWN,
                        updated_at=func.now(),
                    )
                )
