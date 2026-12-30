"""Поколение ящика и позиция обработанного письма."""

from dataclasses import dataclass

from sqlalchemy import update
from sqlalchemy.dialects.postgresql import insert

from app.infra.mail.context import MailContext
from app.infra.models import MailCursor


@dataclass(frozen=True)
class MailCursorRepository:
    """Поколение ящика и позиция обработанного письма."""

    context: MailContext

    async def ensure_cursor(self) -> None:
        """Создаёт отсутствующий курсор ящика без изменения существующего."""
        async with self.context.session.begin():
            await self.context.session.execute(
                insert(MailCursor).values(mailbox=self.context.mailbox).on_conflict_do_nothing()
            )

    async def cursor(self) -> tuple[int | None, int | None]:
        """Возвращает UIDVALIDITY и последний обработанный UID."""
        async with self.context.session.begin():
            row = await self.context.session.get(MailCursor, self.context.mailbox)
            if row is None:
                raise RuntimeError("Курсор почтового ящика не инициализирован")
            return row.validity, row.uid

    async def initialize_cursor(self, validity: int, uid: int) -> None:
        """Запоминает начальное поколение и UID пустого ящика."""
        async with self.context.session.begin():
            await self.context.session.execute(
                update(MailCursor)
                .where(MailCursor.mailbox == self.context.mailbox, MailCursor.validity.is_(None))
                .values(validity=validity, uid=uid)
            )
