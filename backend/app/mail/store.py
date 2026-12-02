"""Транзакционное состояние почтового процесса в PostgreSQL."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.infra.database import engine_from_pool
from app.infra.models import (
    MailCursor,
    MailMessage,
    MailPendingOutgoing,
    MailPendingReadFlag,
    MailPendingSentCopy,
)
from app.services.mailbox import IncomingMail


class MailStore:
    def __init__(self, pool, mailbox: str):
        self.pool = pool
        self.engine = engine_from_pool(pool)
        self.mailbox = mailbox.strip().casefold()
        if not self.mailbox:
            raise ValueError("Не настроен MAIL_ADDRESS")

    def message_filter(self, model, message_id):
        return (model.mailbox == self.mailbox, model.message_id == message_id)

    async def ensure_cursor(self):
        async with AsyncSession(self.engine) as db, db.begin():
            await db.execute(
                insert(MailCursor).values(mailbox=self.mailbox).on_conflict_do_nothing()
            )

    async def cursor(self):
        async with AsyncSession(self.engine) as db:
            row = await db.get(MailCursor, self.mailbox)
            if row is None:
                raise RuntimeError("Курсор почтового ящика не инициализирован")
            return row.validity, row.uid

    async def initialize_cursor(self, validity: int, uid: int):
        async with AsyncSession(self.engine) as db, db.begin():
            await db.execute(
                update(MailCursor)
                .where(MailCursor.mailbox == self.mailbox, MailCursor.validity.is_(None))
                .values(validity=validity, uid=uid)
            )

    async def advance_cursor(self, uid: int):
        async with AsyncSession(self.engine) as db, db.begin():
            await db.execute(
                update(MailCursor)
                .where(MailCursor.mailbox == self.mailbox)
                .values(uid=func.greatest(MailCursor.uid, uid))
            )

    async def get_status(self, message_id: str):
        async with AsyncSession(self.engine) as db:
            return await db.scalar(
                select(MailMessage.status).where(*self.message_filter(MailMessage, message_id))
            )

    async def start_message(self, message: IncomingMail, validity: int) -> bool:
        async with AsyncSession(self.engine) as db, db.begin():
            stmt = insert(MailMessage).values(
                mailbox=self.mailbox,
                message_id=message.message_id,
                uid=message.uid,
                validity=validity,
                status="processing",
                sender=message.sender,
                subject=message.subject,
                request_text=message.text,
                received_at=message.received_at or datetime.now(UTC),
                received_at_source="imap" if message.received_at else "observed",
            )
            return bool(
                await db.scalar(stmt.on_conflict_do_nothing().returning(MailMessage.message_id))
            )

    async def set_category(self, message_id: str, category: str):
        async with AsyncSession(self.engine) as db, db.begin():
            values = {"category": category, "updated_at": func.now()}
            if category == "other":
                values.update(sender=None, subject=None, request_text=None)
            await db.execute(
                update(MailMessage)
                .where(*self.message_filter(MailMessage, message_id))
                .values(**values)
            )

    async def finish_message(
        self, message_id: str, uid: int, status: str, *, read: tuple[int, int] | None = None
    ):
        async with AsyncSession(self.engine) as db, db.begin():
            await db.execute(
                update(MailMessage)
                .where(*self.message_filter(MailMessage, message_id))
                .values(status=status, updated_at=func.now())
            )
            await db.execute(
                update(MailCursor)
                .where(MailCursor.mailbox == self.mailbox)
                .values(uid=func.greatest(MailCursor.uid, uid))
            )
            if read:
                await db.execute(
                    insert(MailPendingReadFlag)
                    .values(mailbox=self.mailbox, validity=read[0], uid=read[1])
                    .on_conflict_do_nothing()
                )

    async def queue_reply(
        self, message: IncomingMail, validity: int, raw: bytes, text: str, pdf: bytes | None,
        *, listing_url: str | None = None,
    ):
        async with AsyncSession(self.engine) as db, db.begin():
            db.add(
                MailPendingOutgoing(
                    mailbox=self.mailbox,
                    message_id=message.message_id,
                    uid=message.uid,
                    validity=validity,
                    message=raw,
                    state="queued",
                )
            )
            await db.execute(
                update(MailMessage)
                .where(*self.message_filter(MailMessage, message.message_id))
                .values(
                    status="queued",
                    response_text=text,
                    response_has_pdf=pdf is not None,
                    response_pdf=pdf,
                    listing_url=listing_url,
                    updated_at=func.now(),
                )
            )
            await db.execute(
                update(MailCursor)
                .where(MailCursor.mailbox == self.mailbox)
                .values(uid=func.greatest(MailCursor.uid, message.uid))
            )

    async def due_outgoing(self):
        async with AsyncSession(self.engine) as db:
            return (
                (
                    await db.execute(
                        select(MailPendingOutgoing.message_id)
                        .where(
                            MailPendingOutgoing.mailbox == self.mailbox,
                            MailPendingOutgoing.state == "queued",
                            MailPendingOutgoing.next_attempt <= func.now(),
                        )
                        .order_by(
                            MailPendingOutgoing.next_attempt,
                            MailPendingOutgoing.created_at,
                            MailPendingOutgoing.message_id,
                        )
                        .limit(20)
                    )
                )
                .mappings()
                .all()
            )

    async def claim_outgoing(self, message_id: str):
        async with AsyncSession(self.engine) as db, db.begin():
            stmt = update(MailPendingOutgoing).where(
                *self.message_filter(MailPendingOutgoing, message_id),
                MailPendingOutgoing.state == "queued",
                MailPendingOutgoing.next_attempt <= func.now(),
            )
            return (
                (
                    await db.execute(
                        stmt.values(state="sending").returning(
                            MailPendingOutgoing.message_id,
                            MailPendingOutgoing.uid,
                            MailPendingOutgoing.validity,
                            MailPendingOutgoing.message,
                            MailPendingOutgoing.attempts,
                        )
                    )
                )
                .mappings()
                .first()
            )

    async def retry_outgoing(self, message_id: str, attempts: int, delay: int):
        async with AsyncSession(self.engine) as db, db.begin():
            await db.execute(
                update(MailPendingOutgoing)
                .where(
                    *self.message_filter(MailPendingOutgoing, message_id),
                    MailPendingOutgoing.state == "sending",
                )
                .values(
                    state="queued",
                    attempts=attempts,
                    next_attempt=func.now() + timedelta(seconds=delay),
                )
            )

    async def unknown_outgoing(self, message_id: str):
        async with AsyncSession(self.engine) as db, db.begin():
            await db.execute(
                update(MailPendingOutgoing)
                .where(
                    *self.message_filter(MailPendingOutgoing, message_id),
                    MailPendingOutgoing.state == "sending",
                )
                .values(state="unknown")
            )
            await db.execute(
                update(MailMessage)
                .where(*self.message_filter(MailMessage, message_id))
                .values(status="failed_or_delivery_unknown", updated_at=func.now())
            )

    async def sent_outgoing(
        self, message_id: str, uid: int, validity: int, outgoing_id: str, raw: bytes
    ):
        async with AsyncSession(self.engine) as db, db.begin():
            pending = await db.scalar(
                select(MailPendingOutgoing)
                .where(
                    *self.message_filter(MailPendingOutgoing, message_id),
                    MailPendingOutgoing.state == "sending",
                )
                .with_for_update()
            )
            if not pending:
                raise RuntimeError("Состояние отправки изменилось; требуется ручная проверка")
            await db.execute(
                update(MailMessage)
                .where(*self.message_filter(MailMessage, message_id))
                .values(status="sent", sent_at=func.now(), updated_at=func.now())
            )
            await db.execute(
                insert(MailPendingReadFlag)
                .values(mailbox=self.mailbox, validity=validity, uid=uid)
                .on_conflict_do_nothing()
            )
            await db.execute(
                insert(MailPendingSentCopy)
                .values(mailbox=self.mailbox, message_id=outgoing_id, message=raw)
                .on_conflict_do_nothing()
            )
            await db.delete(pending)

    async def recover_sending(self):
        async with AsyncSession(self.engine) as db, db.begin():
            ids = (
                await db.scalars(
                    update(MailPendingOutgoing)
                    .where(
                        MailPendingOutgoing.mailbox == self.mailbox,
                        MailPendingOutgoing.state == "sending",
                    )
                    .values(state="unknown")
                    .returning(MailPendingOutgoing.message_id)
                )
            ).all()
            if ids:
                await db.execute(
                    update(MailMessage)
                    .where(MailMessage.mailbox == self.mailbox, MailMessage.message_id.in_(ids))
                    .values(status="failed_or_delivery_unknown", updated_at=func.now())
                )

    async def pending_flags(self, validity: int):
        async with AsyncSession(self.engine) as db:
            return (
                (
                    await db.execute(
                        select(MailPendingReadFlag.uid)
                        .where(
                            MailPendingReadFlag.mailbox == self.mailbox,
                            MailPendingReadFlag.validity == validity,
                        )
                        .order_by(MailPendingReadFlag.uid)
                        .limit(20)
                    )
                )
                .mappings()
                .all()
            )

    async def delete_flag(self, validity: int, uid: int):
        async with AsyncSession(self.engine) as db, db.begin():
            await db.execute(
                delete(MailPendingReadFlag).where(
                    MailPendingReadFlag.mailbox == self.mailbox,
                    MailPendingReadFlag.validity == validity,
                    MailPendingReadFlag.uid == uid,
                )
            )

    async def pending_copies(self):
        async with AsyncSession(self.engine) as db:
            return (
                (
                    await db.execute(
                        select(MailPendingSentCopy.message_id, MailPendingSentCopy.message)
                        .where(MailPendingSentCopy.mailbox == self.mailbox)
                        .order_by(MailPendingSentCopy.created_at, MailPendingSentCopy.message_id)
                        .limit(20)
                    )
                )
                .mappings()
                .all()
            )

    async def delete_copy(self, message_id: str):
        async with AsyncSession(self.engine) as db, db.begin():
            await db.execute(
                delete(MailPendingSentCopy).where(
                    *self.message_filter(MailPendingSentCopy, message_id)
                )
            )
