"""Поколение ящика и позиция обработанного письма."""

from dataclasses import dataclass

from sqlalchemy import update
from sqlalchemy.dialects.postgresql import insert

from app.infra.mail.context import MailContext
from app.infra.models import MailCursor


@dataclass(frozen=True)
class MailCursorRepository:
    """Поколение ящика и позиция обработанного письма.

    :ivar context: Сессия и настройки обработки почты.
    """

    context: MailContext

    async def ensure_cursor(self) -> None:
        """Создаёт отсутствующий курсор ящика без изменения существующего."""
        async with self.context.session.begin():
            await self.context.session.execute(
                insert(MailCursor).values(mailbox=self.context.mailbox).on_conflict_do_nothing()
            )

    async def cursor(self) -> tuple[int | None, int | None]:
        """Возвращает UIDVALIDITY и последний обработанный UID.

        :returns: Поколение ящика и последний UID или None для неизвестных значений.
        :raises RuntimeError: Курсор почтового ящика не инициализирован.
        """
        async with self.context.session.begin():
            row = await self.context.session.get(MailCursor, self.context.mailbox)
            if row is None:
                raise RuntimeError("Курсор почтового ящика не инициализирован")
            return row.validity, row.uid

    async def initialize_cursor(self, validity: int, uid: int) -> None:
        """Запоминает начальное поколение и UID пустого ящика.

        :param validity: Поколение ящика IMAP (UIDVALIDITY).
        :param uid: Номер письма в текущем поколении ящика.
        """
        async with self.context.session.begin():
            await self.context.session.execute(
                update(MailCursor)
                .where(MailCursor.mailbox == self.context.mailbox, MailCursor.validity.is_(None))
                .values(validity=validity, uid=uid)
            )
