"""Транзакционное состояние почтового процесса в PostgreSQL."""

from datetime import UTC, datetime, timedelta

from app.services.mailbox import IncomingMail


class MailStore:
    def __init__(self, pool, mailbox: str):
        self.pool = pool
        self.mailbox = mailbox.strip().casefold()
        if not self.mailbox:
            raise ValueError("Не настроен MAIL_ADDRESS")

    async def cursor(self):
        async with self.pool.acquire() as c:
            row = await c.fetchrow(
                "SELECT validity,uid FROM mail_cursors WHERE mailbox=$1", self.mailbox
            )
            if row is None:
                raise RuntimeError("Состояние SQLite не импортировано в PostgreSQL")
            return row["validity"], row["uid"]

    async def initialize_cursor(self, validity: int, uid: int):
        async with self.pool.acquire() as c:
            await c.execute(
                "UPDATE mail_cursors SET validity=$2,uid=$3 WHERE mailbox=$1 AND validity IS NULL",
                self.mailbox,
                validity,
                uid,
            )

    async def advance_cursor(self, uid: int):
        async with self.pool.acquire() as c:
            await c.execute(
                "UPDATE mail_cursors SET uid=GREATEST(uid,$2) WHERE mailbox=$1", self.mailbox, uid
            )

    async def get_status(self, message_id: str):
        async with self.pool.acquire() as c:
            return await c.fetchval(
                "SELECT status FROM mail_messages WHERE mailbox=$1 AND message_id=$2",
                self.mailbox,
                message_id,
            )

    async def start_message(self, message: IncomingMail, validity: int) -> bool:
        received_at = message.received_at or datetime.now(UTC)
        source = "imap" if message.received_at else "observed"
        async with self.pool.acquire() as c:
            return bool(
                await c.fetchval(
                    """INSERT INTO mail_messages
                (mailbox,message_id,uid,validity,status,sender,subject,request_text,received_at,received_at_source)
                VALUES($1,$2,$3,$4,'processing',$5,$6,$7,$8,$9)
                ON CONFLICT (mailbox,message_id) DO NOTHING RETURNING true""",
                    self.mailbox,
                    message.message_id,
                    message.uid,
                    validity,
                    message.sender,
                    message.subject,
                    message.text,
                    received_at,
                    source,
                )
            )

    async def set_category(self, message_id: str, category: str):
        async with self.pool.acquire() as c:
            await c.execute(
                """UPDATE mail_messages SET category=$3,updated_at=now(),
                sender=CASE WHEN $3='other' THEN NULL ELSE sender END,
                subject=CASE WHEN $3='other' THEN NULL ELSE subject END,
                request_text=CASE WHEN $3='other' THEN NULL ELSE request_text END
                WHERE mailbox=$1 AND message_id=$2""",
                self.mailbox,
                message_id,
                category,
            )

    async def finish_message(
        self, message_id: str, uid: int, status: str, *, read: tuple[int, int] | None = None
    ):
        async with self.pool.acquire() as c, c.transaction():
            await c.execute(
                "UPDATE mail_messages SET status=$3,updated_at=now() WHERE mailbox=$1 AND message_id=$2",
                self.mailbox,
                message_id,
                status,
            )
            await c.execute(
                "UPDATE mail_cursors SET uid=GREATEST(uid,$2) WHERE mailbox=$1", self.mailbox, uid
            )
            if read:
                await c.execute(
                    "INSERT INTO mail_pending_read_flags(mailbox,validity,uid) VALUES($1,$2,$3) ON CONFLICT DO NOTHING",
                    self.mailbox,
                    *read,
                )

    async def queue_reply(
        self, message: IncomingMail, validity: int, raw: bytes, text: str, pdf: bytes | None
    ):
        async with self.pool.acquire() as c, c.transaction():
            await c.execute(
                """INSERT INTO mail_pending_outgoing(mailbox,message_id,uid,validity,message,state)
                VALUES($1,$2,$3,$4,$5,'queued')""",
                self.mailbox,
                message.message_id,
                message.uid,
                validity,
                raw,
            )
            await c.execute(
                """UPDATE mail_messages SET status='queued',response_text=$3,
                response_has_pdf=$4,response_pdf=$5,updated_at=now() WHERE mailbox=$1 AND message_id=$2""",
                self.mailbox,
                message.message_id,
                text,
                pdf is not None,
                pdf,
            )
            await c.execute(
                "UPDATE mail_cursors SET uid=GREATEST(uid,$2) WHERE mailbox=$1",
                self.mailbox,
                message.uid,
            )

    async def due_outgoing(self):
        async with self.pool.acquire() as c:
            return await c.fetch(
                """SELECT message_id FROM mail_pending_outgoing
                WHERE mailbox=$1 AND state='queued' AND next_attempt<=now()
                ORDER BY next_attempt,created_at,message_id LIMIT 20""",
                self.mailbox,
            )

    async def claim_outgoing(self, message_id: str):
        async with self.pool.acquire() as c:
            return await c.fetchrow(
                """UPDATE mail_pending_outgoing SET state='sending'
                WHERE mailbox=$1 AND message_id=$2 AND state='queued' AND next_attempt<=now()
                RETURNING message_id,uid,validity,message,attempts""",
                self.mailbox,
                message_id,
            )

    async def retry_outgoing(self, message_id: str, attempts: int, delay: int):
        async with self.pool.acquire() as c:
            await c.execute(
                """UPDATE mail_pending_outgoing SET state='queued',attempts=$3,next_attempt=now()+$4::interval
                WHERE mailbox=$1 AND message_id=$2 AND state='sending' """,
                self.mailbox,
                message_id,
                attempts,
                timedelta(seconds=delay),
            )

    async def unknown_outgoing(self, message_id: str):
        async with self.pool.acquire() as c, c.transaction():
            await c.execute(
                "UPDATE mail_pending_outgoing SET state='unknown' WHERE mailbox=$1 AND message_id=$2 AND state='sending'",
                self.mailbox,
                message_id,
            )
            await c.execute(
                "UPDATE mail_messages SET status='failed_or_delivery_unknown',updated_at=now() WHERE mailbox=$1 AND message_id=$2",
                self.mailbox,
                message_id,
            )

    async def sent_outgoing(
        self, message_id: str, uid: int, validity: int, outgoing_id: str, raw: bytes
    ):
        async with self.pool.acquire() as c, c.transaction():
            pending = await c.fetchval(
                "SELECT true FROM mail_pending_outgoing WHERE mailbox=$1 AND message_id=$2 AND state='sending' FOR UPDATE",
                self.mailbox,
                message_id,
            )
            if not pending:
                raise RuntimeError("Состояние отправки изменилось; требуется ручная проверка")
            await c.execute(
                "UPDATE mail_messages SET status='sent',sent_at=now(),updated_at=now() WHERE mailbox=$1 AND message_id=$2",
                self.mailbox,
                message_id,
            )
            await c.execute(
                "INSERT INTO mail_pending_read_flags(mailbox,validity,uid) VALUES($1,$2,$3) ON CONFLICT DO NOTHING",
                self.mailbox,
                validity,
                uid,
            )
            await c.execute(
                "INSERT INTO mail_pending_sent_copies(mailbox,message_id,message) VALUES($1,$2,$3) ON CONFLICT DO NOTHING",
                self.mailbox,
                outgoing_id,
                raw,
            )
            await c.execute(
                "DELETE FROM mail_pending_outgoing WHERE mailbox=$1 AND message_id=$2 AND state='sending'",
                self.mailbox,
                message_id,
            )

    async def recover_sending(self):
        """Never resend SMTP messages whose previous submission result is unknown."""
        async with self.pool.acquire() as c, c.transaction():
            rows = await c.fetch(
                "UPDATE mail_pending_outgoing SET state='unknown' WHERE mailbox=$1 AND state='sending' RETURNING message_id",
                self.mailbox,
            )
            if rows:
                await c.execute(
                    "UPDATE mail_messages SET status='failed_or_delivery_unknown',updated_at=now() WHERE mailbox=$1 AND message_id=ANY($2::text[])",
                    self.mailbox,
                    [row["message_id"] for row in rows],
                )

    async def pending_flags(self, validity: int):
        async with self.pool.acquire() as c:
            return await c.fetch(
                "SELECT uid FROM mail_pending_read_flags WHERE mailbox=$1 AND validity=$2 ORDER BY uid LIMIT 20",
                self.mailbox,
                validity,
            )

    async def delete_flag(self, validity: int, uid: int):
        async with self.pool.acquire() as c:
            await c.execute(
                "DELETE FROM mail_pending_read_flags WHERE mailbox=$1 AND validity=$2 AND uid=$3",
                self.mailbox,
                validity,
                uid,
            )

    async def pending_copies(self):
        async with self.pool.acquire() as c:
            return await c.fetch(
                "SELECT message_id,message FROM mail_pending_sent_copies WHERE mailbox=$1 ORDER BY created_at,message_id LIMIT 20",
                self.mailbox,
            )

    async def delete_copy(self, message_id: str):
        async with self.pool.acquire() as c:
            await c.execute(
                "DELETE FROM mail_pending_sent_copies WHERE mailbox=$1 AND message_id=$2",
                self.mailbox,
                message_id,
            )
