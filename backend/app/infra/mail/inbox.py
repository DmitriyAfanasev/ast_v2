"""Приём входящих сообщений и восстановление содержимого."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import and_, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.sql.elements import ColumnElement

from app.infra.mail.context import (
    MailContext,
    ignored_fields,
    incoming_fields,
)
from app.infra.mail.feedback import MailFeedbackRepository
from app.infra.models import (
    MailCursor,
    MailMessage,
)
from app.services.mailbox import IncomingMail


@dataclass(frozen=True)
class MailInboxRepository:
    """Приём входящих сообщений и восстановление содержимого.

    :ivar context: Сессия и настройки обработки почты.
    """

    context: MailContext

    async def ingest(self, validity: int, messages: Sequence[IncomingMail]) -> None:
        """Сохраняет новые письма и сдвигает курсор в одной транзакции.

        :param validity: Поколение ящика IMAP (UIDVALIDITY).
        :param messages: Сообщения в порядке обработки.
        :raises RuntimeError: Поколение ящика изменилось при сохранении почты.
        """
        if not messages:
            return
        async with self.context.session.begin():
            feedback_ids = await MailFeedbackRepository(self.context).receive_feedback(
                messages, validity
            )
            incoming = [
                {
                    "mailbox": self.context.mailbox,
                    "message_id": message.message_id,
                    "uid": message.uid,
                    "validity": validity,
                    "status": "ignored_other"
                    if message.message_id in feedback_ids
                    else "pending_processing",
                    "category": "other" if message.message_id in feedback_ids else None,
                    **incoming_fields(message),
                    "received_at": message.received_at or datetime.now(UTC),
                    "received_at_source": "imap" if message.received_at else "observed",
                }
                for message in messages
                if message.sender.strip().casefold() != self.context.mailbox
            ]
            if incoming:
                await self.context.session.execute(
                    insert(MailMessage).values(incoming).on_conflict_do_nothing()
                )
            cursor = await self.context.session.scalar(
                update(MailCursor)
                .where(MailCursor.mailbox == self.context.mailbox, MailCursor.validity == validity)
                .values(uid=func.greatest(MailCursor.uid, max(message.uid for message in messages)))
                .returning(MailCursor.uid)
            )
            if cursor is None:
                raise RuntimeError("IMAP UIDVALIDITY changed while saving mail")

    def _missing_content(self, validity: int) -> ColumnElement[bool]:
        """Находит старые записи, очищенные до появления ручного пересмотра.

        :param validity: Поколение ящика IMAP (UIDVALIDITY).
        :returns: Условие отбора записей в базе.
        """
        return and_(
            MailMessage.mailbox == self.context.mailbox,
            MailMessage.validity == validity,
            MailMessage.status == "ignored_other",
            MailMessage.category == "other",
            MailMessage.sender.is_(None),
            MailMessage.incoming_automated.is_(None),
        )

    async def missing_uids(self, validity: int, before: int | None) -> list[int]:
        """Читает до 20 UID для восстановления, начиная с последних писем.

        :param validity: Поколение ящика IMAP (UIDVALIDITY).
        :param before: Верхняя граница предыдущей страницы.
        :returns: UID отсутствующих писем.
        """
        query = select(MailMessage.uid).where(self._missing_content(validity))
        if before is not None:
            query = query.where(MailMessage.uid < before)
        async with self.context.session.begin():
            uids = await self.context.session.scalars(
                query.order_by(MailMessage.uid.desc()).limit(20)
            )
            return list(uids)

    async def restore_ignored(self, validity: int, messages: Sequence[IncomingMail]) -> None:
        """Восстанавливает совпавшие UID и Message-ID без изменения очереди и курсора.

        :param validity: Поколение ящика IMAP (UIDVALIDITY).
        :param messages: Сообщения в порядке обработки.
        """
        async with self.context.session.begin():
            for message in messages:
                if message.parse_error or message.sender.strip().casefold() == self.context.mailbox:
                    continue
                await self.context.session.execute(
                    update(MailMessage)
                    .where(
                        self._missing_content(validity),
                        MailMessage.uid == message.uid,
                        MailMessage.message_id == message.message_id,
                    )
                    .values(**ignored_fields(message), updated_at=func.now()),
                )
