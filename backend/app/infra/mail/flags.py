"""Отложенные флаги и архивные копии IMAP."""

from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import delete, select
from sqlalchemy.engine import RowMapping

from app.infra.mail.context import MailContext
from app.infra.models import (
    MailMessage,
    MailPendingReadFlag,
    MailPendingSentCopy,
)


@dataclass(frozen=True)
class MailFlagsRepository:
    """Отложенные флаги и архивные копии IMAP.

    :ivar context: Сессия и настройки обработки почты.
    """

    context: MailContext

    async def pending_flags(self, validity: int) -> Sequence[RowMapping]:
        """Исключает старые флаги не-заявок и возвращает ожидающие прочтения UID.

        :param validity: Поколение ящика IMAP (UIDVALIDITY).
        :returns: Письма, ожидающие синхронизации.
        """
        async with self.context.session.begin():
            ignored = (
                select(MailMessage.uid)
                .where(
                    MailMessage.mailbox == MailPendingReadFlag.mailbox,
                    MailMessage.validity == MailPendingReadFlag.validity,
                    MailMessage.uid == MailPendingReadFlag.uid,
                    MailMessage.status == "ignored_other",
                )
                .exists()
            )
            await self.context.session.execute(
                delete(MailPendingReadFlag).where(
                    MailPendingReadFlag.mailbox == self.context.mailbox,
                    MailPendingReadFlag.validity == validity,
                    ignored,
                ),
            )
            return (
                (
                    await self.context.session.execute(
                        select(MailPendingReadFlag.uid)
                        .where(
                            MailPendingReadFlag.mailbox == self.context.mailbox,
                            MailPendingReadFlag.validity == validity,
                        )
                        .order_by(MailPendingReadFlag.uid)
                        .limit(20)
                    )
                )
                .mappings()
                .all()
            )

    async def delete_flag(self, validity: int, uid: int) -> None:
        """Удаляет отложенный флаг после успешной установки.

        :param validity: Поколение ящика IMAP (UIDVALIDITY).
        :param uid: Номер письма в текущем поколении ящика.
        """
        async with self.context.session.begin():
            await self.context.session.execute(
                delete(MailPendingReadFlag).where(
                    MailPendingReadFlag.mailbox == self.context.mailbox,
                    MailPendingReadFlag.validity == validity,
                    MailPendingReadFlag.uid == uid,
                )
            )

    async def pending_copies(self) -> Sequence[RowMapping]:
        """Возвращает копии отправленных писем, ожидающие архивации.

        :returns: Письма, ожидающие синхронизации.
        """
        async with self.context.session.begin():
            return (
                (
                    await self.context.session.execute(
                        select(MailPendingSentCopy.message_id, MailPendingSentCopy.message)
                        .where(MailPendingSentCopy.mailbox == self.context.mailbox)
                        .order_by(MailPendingSentCopy.created_at, MailPendingSentCopy.message_id)
                        .limit(20)
                    )
                )
                .mappings()
                .all()
            )

    async def delete_copy(self, message_id: str) -> None:
        """Удаляет отложенную копию после сохранения в папке отправленных.

        :param message_id: Идентификатор сообщения.
        """
        async with self.context.session.begin():
            await self.context.session.execute(
                delete(MailPendingSentCopy).where(
                    *self.context.message_filter(MailPendingSentCopy, message_id)
                )
            )
