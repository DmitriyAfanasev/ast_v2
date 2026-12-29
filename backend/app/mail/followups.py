"""Сверка отправленных КП и резервирование касаний в почтовом воркере."""

import asyncio
import imaplib
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, time
from email import policy
from email.message import EmailMessage
from typing import Protocol

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import aliased, defer

from app.domain.followups import SAMARA, reminder_due, reminder_text
from app.infra.models import MailFeedback, MailMessage, MailPendingSentCopy
from app.mail.store import MailStore
from app.services.mailbox import FollowupThread, ImapReadError, RetryableSendError

log = logging.getLogger(__name__)
OPEN = ("claim_only", "call_pending", "call_ready", "call_open")
UNKNOWN = "SMTP не подтверждён"
IMAP = "Сбой сверки IMAP"
CHECK_SENT = "Проверьте исходящую ветку и адрес"


class FollowupMailbox(Protocol):
    """Проверяет обе папки ящика и отправляет письмо единственному адресату."""

    def verified_sent_thread(self, thread: FollowupThread) -> bool:
        """Подтверждает точные заголовки исходящих."""
        ...

    def verified_request(self, thread: FollowupThread, cursor: int) -> bool:
        """Сверяет поколение, исходную заявку и отсутствие ответов."""
        ...

    def build_followup(self, thread: FollowupThread, text: str) -> EmailMessage:
        """Создаёт текстовый ответ без копий."""
        ...

    def send_prepared(self, message: EmailMessage) -> None:
        """Передаёт подготовленное сообщение по SMTP."""
        ...


@dataclass(frozen=True)
class Candidate:
    """Снимок заявки для сверки без удержания транзакции во время IMAP."""

    thread: FollowupThread
    sent: datetime
    vehicle: str
    mismatch: bool


def _available(entry: MailFeedback) -> bool:
    """Разрешает только свободный слот без неопределённой предыдущей попытки."""
    return (
        entry.state in OPEN
        and not entry.response_id
        and not entry.followup_id
        and not entry.stop_reason
        and not entry.second_id
        and bool(entry.first_id) == bool(entry.first_at)
    )


async def _candidates(store: MailStore, now: datetime, validity: int) -> list[Candidate]:
    """Выбирает подтверждённые КП без загрузки PDF и старых тел писем обратной связи."""
    f, m = MailFeedback, MailMessage
    assert store.followups.since
    start = datetime.combine(store.followups.since, time.min, SAMARA)
    cutoff = now.replace(hour=17, minute=0, second=0, microsecond=0)
    previous = aliased(MailMessage)
    duplicate = (
        select(previous.uid)
        .where(
            previous.mailbox == m.mailbox,
            previous.validity == m.validity,
            previous.uid < m.uid,
            previous.response_has_pdf.is_(True),
            previous.sent_at.is_not(None),
            func.lower(previous.sender) == func.lower(m.sender),
            previous.subject.is_not_distinct_from(m.subject),
            previous.request_text.is_not_distinct_from(m.request_text),
        )
        .exists()
    )
    async with store.session.begin():
        rows = await store.session.execute(
            select(
                f,
                m.uid,
                m.sender,
                m.subject,
                m.request_text,
                m.offer_vehicle,
                m.sent_at,
                m.search_summary,
                m.response_text,
                m.processing_error,
            )
            .options(defer(f.message))
            .join(m, (m.mailbox == f.mailbox) & (m.message_id == f.request_id))
            .where(
                f.mailbox == store.mailbox,
                f.state.in_(OPEN),
                f.stop_reason.is_(None),
                f.response_id.is_(None),
                f.followup_id.is_(None),
                f.second_id.is_(None),
                m.validity == validity,
                m.status == "sent",
                m.category == "request",
                m.response_has_pdf.is_(True),
                m.sent_at.between(start, cutoff),
                ~duplicate,
            )
            .order_by(m.sent_at, m.uid)
            .execution_options(populate_existing=True),
        )
        result = []
        for row in rows:
            entry = row[0]
            sender, subject, body = row.sender, row.subject, row.request_text
            vehicle, sent = row.offer_vehicle, row.sent_at
            if not _available(entry) or not store.followups.accepts(
                store.mailbox,
                sender or "",
                subject or "",
                body or "",
            ):
                continue
            if reminder_due(sent, entry.first_at, entry.pause, store.work_hours) > now:
                continue
            if entry.first_at and not store.work_hours.is_workday(now.date()):
                continue
            thread = FollowupThread(
                row.uid,
                validity,
                entry.request_id,
                entry.offer_id,
                entry.first_id,
                sender,
                subject or "",
            )
            mismatch = (
                not vehicle
                or not vehicle.strip()
                or bool(row.processing_error)
                or "выше бюджета" in (row.search_summary or "").casefold()
                or "не удалось подготовить кп" in (row.response_text or "").casefold()
            )
            result.append(Candidate(thread, sent, vehicle or "", mismatch))
        return result


async def _reserve(
    store: MailStore,
    item: Candidate,
    now: datetime,
    outgoing_id: str | None,
    problem: str | None,
) -> bool:
    """До SMTP фиксирует Message-ID и неопределённый результат, переживающие сбой процесса."""
    t = item.thread
    f, m = MailFeedback, MailMessage
    async with store.session.begin():
        entry = await store.session.scalar(
            select(f)
            .join(m, (m.mailbox == f.mailbox) & (m.message_id == f.request_id))
            .where(
                f.mailbox == store.mailbox,
                f.request_id == t.request_id,
                f.offer_id == t.offer_id,
                m.status == "sent",
                m.validity == t.validity,
                m.uid == t.uid,
                m.sender == t.recipient,
                m.sent_at == item.sent,
                func.coalesce(m.offer_vehicle, "") == item.vehicle,
                m.response_has_pdf.is_(True),
                m.category == "request",
            )
            .execution_options(populate_existing=True)
            .with_for_update(),
        )
        if not entry or not _available(entry) or entry.first_id != t.first_id:
            return False
        if reminder_due(item.sent, entry.first_at, entry.pause, store.work_hours) > now:
            return False
        if problem:
            entry.followup_error = problem
            entry.error_at = now
            if problem == CHECK_SENT and await store.session.scalar(
                select(MailPendingSentCopy.message_id).where(
                    MailPendingSentCopy.mailbox == store.mailbox,
                    MailPendingSentCopy.message_id == (t.first_id or t.offer_id),
                ),
            ):
                return False
            if problem != IMAP:
                entry.stop_reason = "review"
                entry.stopped_at = now
            return False
        if not outgoing_id:
            raise ValueError("Отсутствует Message-ID касания")
        if t.first_id:
            entry.second_id = outgoing_id
        else:
            entry.first_id = outgoing_id
        entry.followup_error = UNKNOWN
        entry.error_at = now
        return True


async def _finish(
    store: MailStore,
    thread: FollowupThread,
    outgoing: EmailMessage,
    now: datetime,
    submitted: bool,
) -> None:
    """Сохраняет подтверждённое касание и копию либо освобождает слот при отказе до SMTP."""
    async with store.session.begin():
        entry = await store.session.get(
            MailFeedback,
            (store.mailbox, thread.request_id),
            with_for_update=True,
            populate_existing=True,
        )
        mid = str(outgoing["Message-ID"])
        if not entry or mid != (entry.second_id if thread.first_id else entry.first_id):
            raise RuntimeError("Резерв касания изменился")
        if not submitted:
            if thread.first_id:
                entry.second_id = None
            else:
                entry.first_id = None
            entry.followup_error = "Нет подключения к SMTP"
            return
        if thread.first_id:
            entry.second_at = now
        else:
            entry.first_at = now
        entry.followup_error = None
        entry.error_at = None
        await store.session.execute(
            insert(MailPendingSentCopy)
            .values(
                mailbox=store.mailbox, message_id=mid, message=outgoing.as_bytes(policy=policy.SMTP)
            )
            .on_conflict_do_nothing(),
        )


async def send_followups(
    store: MailStore,
    mailbox: FollowupMailbox,
    now: datetime | None = None,
) -> None:
    """После разбора входящих проверяет каждую заявку в течение часа с 17:00 по Самаре."""
    current = (now or datetime.now(UTC)).astimezone(SAMARA)
    if current.hour != 17 or not store.followups.enabled(store.mailbox):
        return
    validity, cursor = await store.cursor()
    if validity is None or cursor is None:
        return
    for item in await _candidates(store, current, validity):
        thread = item.thread
        problem = None
        try:
            if item.mismatch:
                problem = "КП требует исправления"
            elif not await asyncio.to_thread(mailbox.verified_sent_thread, thread):
                problem = CHECK_SENT
            elif not await asyncio.to_thread(mailbox.verified_request, thread, cursor):
                problem = "Проверьте заявку и ответы"
            if problem:
                await _reserve(store, item, current, None, problem)
                log.warning("Сопровождение UID %s остановлено: %s", thread.uid, problem)
                continue
            outgoing = mailbox.build_followup(thread, reminder_text(item.vehicle, item.sent))
        except (ImapReadError, OSError, imaplib.IMAP4.error):
            await _reserve(store, item, current, None, IMAP)
            log.warning("Не завершена сверка IMAP для UID %s", thread.uid)
            return
        except ValueError:
            await _reserve(store, item, current, None, "Ошибка заголовков")
            log.warning("Повреждены заголовки для UID %s", thread.uid)
            continue
        attempt = now or datetime.now(UTC)
        if attempt.astimezone(SAMARA).hour != 17:
            return
        if not await _reserve(store, item, attempt, str(outgoing["Message-ID"]), None):
            continue
        try:
            await asyncio.to_thread(mailbox.send_prepared, outgoing)
        except RetryableSendError:
            await _finish(store, thread, outgoing, attempt, False)
            log.warning("SMTP недоступен до передачи касания UID %s", thread.uid)
            return
        except OSError as error:
            log.error("Нет подтверждения касания UID %s (%s)", thread.uid, type(error).__name__)
            continue
        except Exception:
            log.exception("Нет подтверждения касания UID %s, повтор отключён", thread.uid)
            continue
        await _finish(store, thread, outgoing, now or datetime.now(UTC), True)
        log.info("Касание %s по UID %s отправлено", 2 if thread.first_id else 1, thread.uid)
