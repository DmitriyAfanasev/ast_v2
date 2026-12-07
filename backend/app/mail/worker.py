"""Почтовый воркер с PostgreSQL: очередь SMTP и история заявок."""

import asyncio
import imaplib
import logging
import os
from decimal import Decimal
from email import policy
from email.parser import BytesParser

from dishka import make_async_container
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import get_settings
from app.core.logging import configure_logging, log_context
from app.infra.container import ApplicationProvider
from app.llm.leasing import MailKind, classify_mail, leasing_client
from app.mail.store import ClaimedMail, MailStore
from app.services.leasing_workflow import OfferPreparationError, prepare_offer
from app.services.mailbox import Mailbox, RetryableSendError
from app.services.offer_progress import OfferStage, ProviderProgress

log = logging.getLogger("app.mail.worker")
MAX_TRANSIENT_RETRY_SECONDS = 300


async def mark_processed_read(store: MailStore, mailbox: Mailbox, uid: int, validity: int) -> bool:
    try:
        await asyncio.to_thread(mailbox.mark_read, uid, validity)
    except Exception:
        log.warning("Unable to mark processed mail UID %s as read; will retry", uid, exc_info=True)
        return False
    await store.delete_flag(validity, uid)
    return True


async def archive_reply(store: MailStore, mailbox: Mailbox, outgoing) -> bool:
    try:
        await asyncio.to_thread(mailbox.archive_sent, outgoing)
    except Exception:
        log.warning(
            "Unable to save sent reply to Sent; will retry without resending", exc_info=True
        )
        return False
    await store.delete_copy(str(outgoing["Message-ID"]))
    return True


async def send_queued_replies(store: MailStore, mailbox: Mailbox):
    for due in await store.due_outgoing():
        entry = await store.claim_outgoing(due["message_id"])
        if entry is None:
            continue
        message_id, uid, validity = entry["message_id"], entry["uid"], entry["validity"]
        with log_context(mail_uid=uid):
            try:
                raw = bytes(entry["message"])
                outgoing = BytesParser(policy=policy.default).parsebytes(raw)
                if not outgoing["Message-ID"]:
                    raise ValueError("Prepared mail has no Message-ID")
                await asyncio.to_thread(mailbox.send_prepared, outgoing)
            except RetryableSendError:
                attempts = entry["attempts"] + 1
                delay = min(30 * 2 ** min(attempts - 1, 4), MAX_TRANSIENT_RETRY_SECONDS)
                await store.retry_outgoing(message_id, attempts, delay)
                log.warning(
                    "SMTP unavailable before submission for UID %s; retry in %s seconds", uid, delay
                )
                continue
            except Exception:
                await store.unknown_outgoing(message_id)
                log.exception("SMTP delivery is unknown; manual review required")
                continue
            await store.sent_outgoing(message_id, uid, validity, str(outgoing["Message-ID"]), raw)
            await archive_reply(store, mailbox, outgoing)
            await mark_processed_read(store, mailbox, uid, validity)


async def process_message(
    store: MailStore, mailbox: Mailbox, claim: ClaimedMail, vat: Decimal, markup: Decimal
) -> None:
    message = claim.message
    failure_reason = "Не удалось определить тип обращения."

    async def report_progress(stage: OfferStage, providers: ProviderProgress | None) -> None:
        await store.set_progress(claim, stage, providers)

    with log_context(mail_uid=message.uid):
        try:
            if message.parse_error:
                await store.set_category(claim, "uncertain")
                await store.finish_message(
                    claim, "invalid_message", processing_error="Не удалось прочитать письмо."
                )
                return
            settings = get_settings()
            kind = (
                MailKind.OTHER
                if message.automated
                else await classify_mail(message.subject, message.text, leasing_client(settings))
            )
            await store.set_category(claim, kind.value)
            if kind != MailKind.REQUEST:
                status = "ignored_other" if kind == MailKind.OTHER else "classification_uncertain"
                await store.finish_message(
                    claim, status, processing_error=failure_reason if kind == MailKind.UNCERTAIN else None
                )
                return
            failure_reason = "Не удалось обработать заявку и подготовить КП."
            offer = await prepare_offer(message.text, settings, vat, markup, report_progress=report_progress)
            pdf = offer.pdf if offer else None
            body = (
                "Направляем предварительное предложение во вложении. Наличие и условия требуют подтверждения."
                if pdf
                else "Подходящий автомобиль по текущей выборке объявлений не найден."
            )
            failure_reason = "Не удалось подготовить ответ к отправке."
            await store.set_progress(claim, OfferStage.PREPARING_REPLY)
            outgoing = Mailbox.build_reply(mailbox, message, body, pdf)
            part = outgoing.get_body(preferencelist=("plain",))
            response_text = part.get_content() if part else body
            await store.queue_reply(
                claim, outgoing.as_bytes(policy=policy.SMTP), response_text, pdf,
                listing_url=offer.listing_url if offer else None,
            )
        except SQLAlchemyError:
            # Restart under the mailbox lock so uncertain database commits are recovered.
            raise
        except Exception as exc:
            log.exception("Mail processing failed")
            await store.finish_message(
                claim,
                "failed_or_delivery_unknown",
                processing_error=str(exc) if isinstance(exc, OfferPreparationError) else failure_reason,
            )


async def process_pending(
    store: MailStore,
    mailbox: Mailbox,
    validity: int,
    vat: Decimal,
    markup: Decimal,
    session_factory: async_sessionmaker[AsyncSession],
    concurrency: int,
) -> None:
    async def process_next() -> bool:
        async with session_factory() as session:
            message_store = MailStore(session, store.mailbox)
            claim = await message_store.claim_message(validity)
            if claim is None:
                return False
            await process_message(message_store, mailbox, claim, vat, markup)
            return True

    while True:
        async with asyncio.TaskGroup() as tasks:
            pending = [tasks.create_task(process_next()) for _ in range(concurrency)]
        if not any(task.result() for task in pending):
            return
        await send_queued_replies(store, mailbox)


async def poll(
    store: MailStore,
    mailbox: Mailbox,
    vat: Decimal,
    markup: Decimal,
    session_factory: async_sessionmaker[AsyncSession],
    concurrency: int,
) -> None:
    expected_validity, cursor = await store.cursor()
    if expected_validity is None:
        validity, uid = await asyncio.to_thread(mailbox.latest_uid)
        await store.initialize_cursor(validity, uid)
        log.info("Initialized mail cursor; existing messages are skipped")
        return
    if cursor is None:
        raise RuntimeError("Курсор почтового ящика повреждён")
    validity, messages = await asyncio.to_thread(mailbox.read_after, cursor)
    if validity != expected_validity:
        raise RuntimeError("IMAP UIDVALIDITY changed; operator must reconcile mailbox state")
    await store.ingest(validity, messages)
    await send_queued_replies(store, mailbox)
    for copy in await store.pending_copies():
        outgoing = BytesParser(policy=policy.default).parsebytes(bytes(copy["message"]))
        if not await archive_reply(store, mailbox, outgoing):
            break
    log.info("Mail check: cursor UID %s, new messages %s", cursor, len(messages))
    await process_pending(store, mailbox, validity, vat, markup, session_factory, concurrency)
    for flag in await store.pending_flags(validity):
        if not await mark_processed_read(store, mailbox, flag["uid"], validity):
            break


async def poll_with_retry_delay(
    store: MailStore,
    mailbox: Mailbox,
    vat: Decimal,
    markup: Decimal,
    failures: int,
    interval: int,
    session_factory: async_sessionmaker[AsyncSession],
    concurrency: int,
) -> tuple[int, int]:
    try:
        await poll(store, mailbox, vat, markup, session_factory, concurrency)
    except (SQLAlchemyError, ExceptionGroup):
        raise
    except (OSError, imaplib.IMAP4.abort):
        failures += 1
        delay = min(30 * 2 ** min(failures - 1, 4), MAX_TRANSIENT_RETRY_SECONDS)
        log.warning("Temporary mail connection failure; retry in %s seconds", delay, exc_info=True)
        return failures, delay
    except Exception:
        log.exception("Mail poll failed; retry in %s seconds", interval)
        return 0, interval
    return 0, interval


async def main():
    settings = get_settings()
    mailbox = Mailbox.from_settings(settings)
    vat = Decimal(os.environ.get("LEASING_VAT_RATE", "0.22"))
    markup = Decimal(os.environ["LEASING_MARKUP_RUB"])
    if not vat.is_finite() or not markup.is_finite() or vat < 0 or markup < 0:
        raise ValueError("Invalid VAT rate or markup")
    container = make_async_container(ApplicationProvider())
    try:
        session_factory = await container.get(async_sessionmaker[AsyncSession])
        async with container() as lock_scope, container() as work_scope:
            lock_session = await lock_scope.get(AsyncSession)
            store = await work_scope.get(MailStore)
            key = "ast-mail-worker:" + store.mailbox
            if not await lock_session.scalar(
                select(func.pg_try_advisory_lock(func.hashtextextended(key, 0)))
            ):
                raise RuntimeError("Для этого почтового ящика уже запущен воркер PostgreSQL")
            try:
                await store.ensure_cursor()
                await store.recover_sending()
                validity, _ = await store.cursor()
                if validity is not None:
                    await store.recover_processing(validity)
                failures = 0
                while True:
                    # Detect a lost session before doing any mailbox work: the
                    # advisory lock is tied to this database connection.
                    await lock_session.execute(select(1))
                    failures, delay = await poll_with_retry_delay(
                        store, mailbox, vat, markup, failures, settings.mail_poll_interval_seconds,
                        session_factory, settings.mail_processing_concurrency,
                    )
                    await asyncio.sleep(delay)
            finally:
                if lock_session.is_active:
                    await lock_session.execute(
                        select(func.pg_advisory_unlock(func.hashtextextended(key, 0)))
                    )
    finally:
        await container.close()


if __name__ == "__main__":
    configure_logging("leasing")
    asyncio.run(main())
