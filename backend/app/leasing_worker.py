"""Single-instance IMAP leasing worker. Run with python -m app.leasing_worker."""

import asyncio
import imaplib
import logging
import os
import sqlite3
from decimal import Decimal
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path

from app.core.config import get_settings
from app.llm.leasing import MailKind, classify_mail, leasing_client
from app.services.leasing_workflow import prepare_offer
from app.services.mailbox import Mailbox

log = logging.getLogger(__name__)
MAX_TRANSIENT_RETRY_SECONDS = 300


async def mark_processed_read(
    db: sqlite3.Connection, mailbox: Mailbox, uid: int, validity: int,
) -> bool:
    try:
        await asyncio.to_thread(mailbox.mark_read, uid, validity)
    except Exception:
        # A mailbox flag failure must never trigger another SMTP submission.
        log.warning("Unable to mark processed mail UID %s as read; will retry", uid, exc_info=True)
        return False
    db.execute("DELETE FROM pending_read_flags WHERE validity=? AND uid=?", (validity, uid))
    db.commit()
    log.info("Mail UID %s marked as read", uid)
    return True


async def archive_reply(db: sqlite3.Connection, mailbox: Mailbox, message: EmailMessage) -> bool:
    try:
        await asyncio.to_thread(mailbox.archive_sent, message)
    except Exception:
        log.warning("Unable to save sent reply to Sent; will retry without resending", exc_info=True)
        return False
    db.execute("DELETE FROM pending_sent_copies WHERE message_id=?", (str(message["Message-ID"]),))
    db.commit()
    log.info("Sent reply saved to Sent folder")
    return True


async def poll_with_retry_delay(
    db: sqlite3.Connection, mailbox: Mailbox, vat: Decimal, markup: Decimal, failures: int,
    interval: int = 60,
) -> tuple[int, int]:
    try:
        await poll(db, mailbox, vat, markup)
    except (OSError, imaplib.IMAP4.abort):
        failures += 1
        delay = min(30 * 2 ** min(failures - 1, 4), MAX_TRANSIENT_RETRY_SECONDS)
        log.warning("Temporary mail connection failure; retry in %s seconds", delay, exc_info=True)
        return failures, delay
    except Exception:
        log.exception("Mail poll failed; retry in %s seconds", interval)
        return 0, interval
    log.info("Mail poll completed")
    return 0, interval


async def poll(db: sqlite3.Connection, mailbox: Mailbox, vat: Decimal, markup: Decimal) -> None:
    db.execute("CREATE TABLE IF NOT EXISTS pending_read_flags "
               "(validity INTEGER NOT NULL, uid INTEGER NOT NULL, PRIMARY KEY (validity, uid))")
    db.execute("CREATE TABLE IF NOT EXISTS pending_sent_copies "
               "(message_id TEXT PRIMARY KEY, message BLOB NOT NULL)")
    db.commit()
    row = db.execute("SELECT validity, uid FROM cursor WHERE id=1").fetchone()
    if row is None:
        validity, uid = await asyncio.to_thread(mailbox.latest_uid)
        db.execute("INSERT INTO cursor VALUES (1, ?, ?)", (validity, uid))
        db.commit()
        log.info("Initialized mail cursor; existing messages are skipped")
        return
    cursor = row[1]
    validity, messages = await asyncio.to_thread(mailbox.read_after, cursor)
    if row and row[0] != validity:
        raise RuntimeError("IMAP UIDVALIDITY changed; operator must reconcile mailbox state")
    copies = db.execute("SELECT message FROM pending_sent_copies ORDER BY rowid LIMIT 20").fetchall()
    for (raw,) in copies:
        outgoing = BytesParser(policy=policy.default).parsebytes(raw)
        if not await archive_reply(db, mailbox, outgoing):
            break
    pending = db.execute(
        "SELECT uid FROM pending_read_flags WHERE validity=? ORDER BY uid LIMIT 20", (validity,)
    ).fetchall()
    for (pending_uid,) in pending:
        if not await mark_processed_read(db, mailbox, pending_uid, validity):
            break
    log.info("Mail check: cursor UID %s, new messages %s", cursor, len(messages))
    for message in messages:
        old = db.execute(
            "SELECT status FROM messages WHERE message_id=?", (message.message_id,)
        ).fetchone()
        if old:
            log.info("Mail UID %s already recorded with status %s", message.uid, old[0])
            db.execute("UPDATE cursor SET uid=? WHERE id=1", (message.uid,))
            db.commit()
            continue
        if message.sender.casefold() == mailbox.settings.address.casefold():
            log.info("Mail UID %s skipped: sent by this mailbox", message.uid)
            db.execute("UPDATE cursor SET uid=? WHERE id=1", (message.uid,))
            db.commit()
            continue
        db.execute(
            "INSERT INTO messages VALUES (?, ?, ?)", (message.message_id, message.uid, "processing")
        )
        db.commit()
        try:
            log.info("Processing mail UID %s", message.uid)
            if message.parse_error:
                db.execute(
                    "UPDATE messages SET status='invalid_message' WHERE message_id=?",
                    (message.message_id,),
                )
                db.execute("UPDATE cursor SET uid=? WHERE id=1", (message.uid,))
                db.commit()
                log.warning("Mail UID %s could not be parsed and was skipped", message.uid)
                continue
            settings = get_settings()
            kind = (
                MailKind.OTHER
                if message.automated
                else await classify_mail(message.subject, message.text, leasing_client(settings))
            )
            if kind != MailKind.REQUEST:
                status = "ignored_other" if kind == MailKind.OTHER else "classification_uncertain"
                log.info("Mail UID %s classified as %s", message.uid, kind)
                db.execute(
                    "UPDATE messages SET status=? WHERE message_id=?", (status, message.message_id)
                )
                db.execute("UPDATE cursor SET uid=? WHERE id=1", (message.uid,))
                if kind == MailKind.OTHER:
                    db.execute("INSERT OR IGNORE INTO pending_read_flags VALUES (?, ?)",
                               (validity, message.uid))
                db.commit()
                if kind == MailKind.OTHER:
                    await mark_processed_read(db, mailbox, message.uid, validity)
                continue
            pdf = await prepare_offer(message.text, settings, vat, markup)
            # Persist before SMTP: a crash can leave an uncertain result, but never auto-resend it.
            db.execute(
                "UPDATE messages SET status='sending' WHERE message_id=?", (message.message_id,)
            )
            db.commit()
            body = (
                "Направляем предварительное предложение во вложении. "
                "Наличие и условия требуют подтверждения."
                if pdf
                else "Подходящий автомобиль по текущей выборке объявлений не найден."
            )
            outgoing = await asyncio.to_thread(mailbox.send_reply, message, body, pdf)
            if not isinstance(outgoing, EmailMessage) or not outgoing.get("Message-ID"):
                raise RuntimeError("SMTP reply is missing the message copy")
            log.info("SMTP accepted reply for UID %s", message.uid)
            status = "sent"
        except Exception:
            log.exception("Processing or sending failed for UID %s", message.uid)
            status = "failed_or_delivery_unknown"
        db.execute("UPDATE messages SET status=? WHERE message_id=?", (status, message.message_id))
        db.execute("UPDATE cursor SET uid=? WHERE id=1", (message.uid,))
        if status == "sent":
            db.execute("INSERT OR IGNORE INTO pending_read_flags VALUES (?, ?)",
                       (validity, message.uid))
            db.execute("INSERT OR IGNORE INTO pending_sent_copies VALUES (?, ?)",
                       (str(outgoing["Message-ID"]), outgoing.as_bytes(policy=policy.SMTP)))
        db.commit()
        if status == "sent":
            await archive_reply(db, mailbox, outgoing)
            await mark_processed_read(db, mailbox, message.uid, validity)


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("fontTools").setLevel(logging.WARNING)
    settings = get_settings()
    mailbox = Mailbox.from_settings(settings)
    vat = Decimal(os.environ.get("LEASING_VAT_RATE", "0.22"))
    markup = Decimal(os.environ["LEASING_MARKUP_RUB"])
    if not vat.is_finite() or not markup.is_finite() or vat < 0 or markup < 0:
        raise ValueError("Invalid VAT rate or markup")
    path = Path(os.environ.get("LEASING_STATE_PATH", "/data/documents/leasing.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS cursor "
            "(id INTEGER PRIMARY KEY, validity INTEGER, uid INTEGER)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS messages "
            "(message_id TEXT PRIMARY KEY, uid INTEGER, status TEXT)"
        )
        db.commit()
        failures = 0
        while True:
            failures, delay = await poll_with_retry_delay(
                db, mailbox, vat, markup, failures, settings.mail_poll_interval_seconds
            )
            await asyncio.sleep(delay)


if __name__ == "__main__":
    asyncio.run(main())
