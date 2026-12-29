"""Выборка КП, резервирование и фиксация касаний в PostgreSQL."""

from dataclasses import dataclass
from datetime import datetime, time

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import aliased, defer
from sqlalchemy.sql import ColumnElement, Select

from app.domain.errors import StateConflict
from app.domain.followups import (
    OPEN_FEEDBACK_STATES,
    SAMARA,
    FollowupCandidate,
    FollowupIssue,
    FollowupThread,
    needs_correction,
    reminder_due,
)
from app.infra.models import MailFeedback, MailMessage, MailPendingSentCopy
from app.mail.store import MailStore


@dataclass(frozen=True)
class PostgresFollowups:
    """Работает в сессии почтового процесса, освобождая блокировки перед сетевыми вызовами."""

    store: MailStore

    def _open_offers(self) -> Select[MailFeedback]:
        """Общие условия для начальной выборки и проверки под блокировкой."""
        f, m = MailFeedback, MailMessage
        return (
            select(f)
            .options(defer(f.message))
            .join(m, (m.mailbox == f.mailbox) & (m.message_id == f.request_id))
            .where(
                f.mailbox == self.store.mailbox,
                f.state.in_(OPEN_FEEDBACK_STATES),
                f.stop_reason.is_(None),
                f.response_id.is_(None),
                f.followup_id.is_(None),
                f.second_id.is_(None),
                m.status == "sent",
                m.category == "request",
                m.response_has_pdf.is_(True),
            )
            .execution_options(populate_existing=True)
        )

    @staticmethod
    def duplicate_offer() -> ColumnElement[bool]:
        """Ищет ранее отправленное КП по той же потребности в текущем поколении ящика."""
        m = MailMessage
        previous = aliased(m)
        return (
            select(previous.uid)
            .correlate(m)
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

    def _due(
        self,
        entry: MailFeedback,
        sent: datetime,
        now: datetime,
    ) -> bool:
        """Повторно учитывает паузу и запрещает отправку при неподтверждённом первом касании."""
        if bool(entry.first_id) != bool(entry.first_at):
            return False
        hours = self.store.work_hours
        return reminder_due(sent, entry.first_at, entry.pause, hours) <= now and (
            entry.first_at is None or hours.is_workday(now.astimezone(SAMARA).date())
        )

    async def candidates(self, now: datetime) -> list[FollowupCandidate]:
        """Возвращает снимки открытых КП без PDF и тел старых писем обратной связи."""
        policy = self.store.followups
        if not policy.since or not policy.enabled(self.store.mailbox):
            return []
        validity, cursor = await self.store.cursor()
        if validity is None or cursor is None:
            return []
        start = datetime.combine(policy.since, time.min, SAMARA)
        cutoff = datetime.combine(now.astimezone(SAMARA).date(), time(17), SAMARA)
        m = MailMessage
        query = (
            self._open_offers()
            .add_columns(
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
            .where(m.validity == validity, m.sent_at.between(start, cutoff), ~self.duplicate_offer())
            .order_by(m.sent_at, m.uid)
        )
        async with self.store.session.begin():
            rows = await self.store.session.execute(query)
            result = []
            for row in rows:
                entry = row[0]
                sender, subject = row.sender or "", row.subject or ""
                if not policy.accepts(self.store.mailbox, sender, subject, row.request_text or ""):
                    continue
                if not self._due(entry, row.sent_at, now):
                    continue
                thread = FollowupThread(
                    row.uid,
                    validity,
                    entry.request_id,
                    entry.offer_id,
                    entry.first_id,
                    sender,
                    subject,
                )
                vehicle = row.offer_vehicle or ""
                mismatch = needs_correction(
                    vehicle,
                    row.processing_error,
                    row.search_summary,
                    row.response_text,
                )
                result.append(FollowupCandidate(thread, cursor, row.sent_at, vehicle, mismatch))
            return result

    async def _lock_due(self, item: FollowupCandidate, now: datetime) -> MailFeedback | None:
        """В текущей транзакции отбрасывает устаревшие снимки после сверки IMAP."""
        thread = item.thread
        f, m = MailFeedback, MailMessage
        entry = await self.store.session.scalar(
            self._open_offers()
            .where(
                f.request_id == thread.request_id,
                f.offer_id == thread.offer_id,
                f.first_id == thread.first_id,
                m.validity == thread.validity,
                m.uid == thread.uid,
                m.sender == thread.recipient,
                m.sent_at == item.sent,
                func.coalesce(m.offer_vehicle, "") == item.vehicle,
            )
            .with_for_update(),
        )
        return entry if entry and self._due(entry, item.sent, now) else None

    async def record_issue(
        self,
        item: FollowupCandidate,
        issue: FollowupIssue,
        now: datetime,
    ) -> None:
        """Останавливает серию для проверки, кроме сбоев IMAP и ожидаемой архивации."""
        async with self.store.session.begin():
            entry = await self._lock_due(item, now)
            if entry is None:
                return
            entry.followup_error = issue.value
            entry.error_at = now
            if issue == FollowupIssue.IMAP:
                return
            if issue == FollowupIssue.SENT and await self._pending_copy(item.thread):
                return
            entry.stop_reason = "review"
            entry.stopped_at = now

    async def _pending_copy(self, thread: FollowupThread) -> bool:
        """Проверяет очередь записи последнего исходящего в Sent без загрузки вложений."""
        copy = MailPendingSentCopy
        pending = await self.store.session.scalar(
            select(copy.message_id).where(
                copy.mailbox == self.store.mailbox,
                copy.message_id == (thread.first_id or thread.offer_id),
            ),
        )
        return pending is not None

    async def reserve(
        self,
        item: FollowupCandidate,
        message_id: str,
        now: datetime,
    ) -> bool:
        """До SMTP фиксирует единственный Message-ID и неопределённый результат попытки."""
        async with self.store.session.begin():
            entry = await self._lock_due(item, now)
            if entry is None:
                return False
            if not message_id:
                raise ValueError("Отсутствует Message-ID касания")
            if item.thread.first_id:
                entry.second_id = message_id
            else:
                entry.first_id = message_id
            entry.followup_error = "SMTP не подтверждён"
            entry.error_at = now
            return True

    async def _lock_reserved(self, thread: FollowupThread, message_id: str) -> MailFeedback:
        """Не позволяет чужой попытке освободить или подтвердить зарезервированное касание."""
        entry = await self.store.session.get(
            MailFeedback,
            (self.store.mailbox, thread.request_id),
            with_for_update=True,
            populate_existing=True,
        )
        if not entry or message_id != (entry.second_id if thread.first_id else entry.first_id):
            raise StateConflict("Резерв касания изменился")
        return entry

    async def release(self, thread: FollowupThread, message_id: str) -> None:
        """Освобождает резерв после гарантированного отказа до передачи письма SMTP."""
        async with self.store.session.begin():
            entry = await self._lock_reserved(thread, message_id)
            if thread.first_id:
                entry.second_id = None
            else:
                entry.first_id = None
            entry.followup_error = "Нет подключения к SMTP"

    async def confirm(
        self,
        thread: FollowupThread,
        message_id: str,
        sent_at: datetime,
        raw: bytes,
    ) -> None:
        """Записывает время и копию подтверждённого письма в одной транзакции."""
        async with self.store.session.begin():
            entry = await self._lock_reserved(thread, message_id)
            if thread.first_id:
                entry.second_at = sent_at
            else:
                entry.first_at = sent_at
            entry.followup_error = None
            entry.error_at = None
            await self.store.session.execute(
                insert(MailPendingSentCopy)
                .values(mailbox=self.store.mailbox, message_id=message_id, message=raw)
                .on_conflict_do_nothing(),
            )
