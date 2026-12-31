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
from app.domain.mail_thread import EmailSearchRequest
from app.infra.models import MailFeedback, MailMessage, MailPendingSentCopy
from app.mail.store import MailStore


@dataclass(frozen=True)
class PostgresFollowups:
    """Работает в сессии почтового процесса, освобождая блокировки перед сетевыми вызовами.

    :ivar store: Хранилище состояния почтового ящика.
    """

    store: MailStore

    def _open_offers(self) -> Select[MailFeedback]:
        """Общие условия для начальной выборки и проверки под блокировкой.

        :returns: Запрос открытых предложений.
        """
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
                f.answer_at.is_(None),
                f.replacement_at.is_(None),
                f.followup_id.is_(None),
                f.second_id.is_(None),
                f.second_at.is_(None),
                m.status == "sent",
                m.category == "request",
                m.response_has_pdf.is_(True),
            )
            .execution_options(populate_existing=True)
        )

    @staticmethod
    def duplicate_offer() -> ColumnElement[bool]:
        """Ищет ранее отправленное КП по той же потребности в текущем поколении ящика.

        :returns: Условие отбора записей в базе.
        """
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
        """Любой резерв, в том числе без подтверждения SMTP, запрещает следующее письмо.

        :param entry: Запись сопровождения заявки.
        :param sent: Время отправки письма.
        :param now: Момент, относительно которого выполняется проверка.
        :returns: True, если наступил срок обработки.
        """
        if entry.first_id is not None or entry.first_at is not None:
            return False
        return reminder_due(sent, None, False, self.store.work_hours) <= now

    async def prepare_calls(self, now: datetime) -> None:
        """Открывает утренний список только после полного чтения INBOX, без отправки писем.

        :param now: Момент, относительно которого выполняется проверка.
        """
        policy, hours = self.store.followups, self.store.work_hours
        local = now.astimezone(SAMARA)
        if (
            not self.store.reports_chat
            or not policy.since
            or not policy.enabled(self.store.mailbox)
            or local.hour != 9
            or not hours.is_workday(local.date())
        ):
            return
        validity, _ = await self.store.cursor()
        if validity is None:
            return
        f, m = MailFeedback, MailMessage
        query = (
            self._open_offers()
            .add_columns(m.sent_at, m.sender, m.subject, m.request_text)
            .where(
                f.call_chat == self.store.reports_chat,
                f.state.in_(("claim_only", "call_pending", "call_ready", "list_ready")),
                f.call_message_id.is_(None),
                f.first_at.is_not(None),
                f.first_id.is_not(None),
                f.followup_error.is_(None),
                m.validity == validity,
                m.sent_at >= datetime.combine(policy.since, time.min, SAMARA),
                ~self.duplicate_offer(),
            )
            .with_for_update(of=f)
        )
        async with self.store.session.begin():
            for row in await self.store.session.execute(query):
                entry = row[0]
                due = reminder_due(row.sent_at, entry.first_at, entry.pause, hours)
                request = EmailSearchRequest(row.subject or "", row.request_text or "")
                if entry.state == "list_ready" and entry.updated_at >= local.replace(
                    minute=0, second=0, microsecond=0,
                ):
                    continue
                if due <= now and policy.recipient(row.sender or "", request):
                    entry.state = "list_ready"
                    entry.due_at = due
                    entry.updated_at = now

    async def candidates(self, now: datetime) -> list[FollowupCandidate]:
        """Возвращает снимки открытых КП без PDF и тел старых писем обратной связи.

        :param now: Момент, относительно которого выполняется проверка.
        :returns: Кандидаты на повторное обращение.
        """
        policy = self.store.followups
        if not policy.since or not policy.enabled(self.store.mailbox):
            return []
        validity, cursor = await self.store.cursor()
        if validity is None or cursor is None:
            return []
        start = datetime.combine(policy.since, time.min, SAMARA)
        cutoff = datetime.combine(now.astimezone(SAMARA).date(), time(17), SAMARA)
        m, f = MailMessage, MailFeedback
        query = (
            self._open_offers()
            .where(f.first_id.is_(None), f.first_at.is_(None))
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
                request = EmailSearchRequest(subject, row.request_text or "")
                thread = FollowupThread(
                    row.uid,
                    validity,
                    entry.request_id,
                    entry.offer_id,
                    entry.first_id,
                    policy.recipient(sender, request) or "",
                    subject,
                    sender,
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
        """В текущей транзакции отбрасывает устаревшие снимки после сверки IMAP.

        :param item: Элемент текущей выборки.
        :param now: Момент, относительно которого выполняется проверка.
        :returns: Захваченная запись с наступившим сроком, если есть, иначе None.
        """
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
                m.sender == (thread.original_sender or thread.recipient),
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
        """Останавливает серию для проверки, кроме сбоев IMAP и ожидаемой архивации.

        :param item: Элемент текущей выборки.
        :param issue: Проблема сопровождения.
        :param now: Момент, относительно которого выполняется проверка.
        """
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
        """Проверяет очередь записи последнего исходящего в Sent без загрузки вложений.

        :param thread: Цепочка писем для повторного обращения.
        :returns: True, если осталась несохранённая копия.
        """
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
        """До SMTP фиксирует единственный Message-ID и неопределённый результат попытки.

        :param item: Элемент текущей выборки.
        :param message_id: Идентификатор сообщения.
        :param now: Момент, относительно которого выполняется проверка.
        :returns: True, если операция зарезервирована.
        :raises ValueError: Отсутствует Message-ID касания.
        """
        async with self.store.session.begin():
            entry = await self._lock_due(item, now)
            if entry is None:
                return False
            if not message_id:
                raise ValueError("Отсутствует Message-ID касания")
            entry.first_id = message_id
            entry.followup_error = "SMTP не подтверждён"
            entry.error_at = now
            return True

    async def _lock_reserved(self, thread: FollowupThread, message_id: str) -> MailFeedback:
        """Не позволяет чужой попытке освободить или подтвердить зарезервированное касание.

        :param thread: Цепочка писем для повторного обращения.
        :param message_id: Идентификатор сообщения.
        :returns: Запись зарезервированной отправки.
        :raises StateConflict: Резерв касания изменился.
        """
        entry = await self.store.session.get(
            MailFeedback,
            (self.store.mailbox, thread.request_id),
            with_for_update=True,
            populate_existing=True,
        )
        if not entry or thread.first_id is not None or message_id != entry.first_id:
            raise StateConflict("Резерв касания изменился")
        return entry

    async def release(self, thread: FollowupThread, message_id: str) -> None:
        """Освобождает резерв после гарантированного отказа до передачи письма SMTP.

        :param thread: Цепочка писем для повторного обращения.
        :param message_id: Идентификатор сообщения.
        """
        async with self.store.session.begin():
            entry = await self._lock_reserved(thread, message_id)
            entry.first_id = None
            entry.followup_error = "Нет подключения к SMTP"

    async def confirm(
        self,
        thread: FollowupThread,
        message_id: str,
        sent_at: datetime,
        raw: bytes,
    ) -> None:
        """Записывает время и копию подтверждённого письма в одной транзакции.

        :param thread: Цепочка писем для повторного обращения.
        :param message_id: Идентификатор сообщения.
        :param sent_at: Момент отправки письма.
        :param raw: Данные до разбора.
        """
        async with self.store.session.begin():
            entry = await self._lock_reserved(thread, message_id)
            entry.first_at = sent_at
            entry.followup_error = None
            entry.error_at = None
            await self.store.session.execute(
                insert(MailPendingSentCopy)
                .values(mailbox=self.store.mailbox, message_id=message_id, message=raw)
                .on_conflict_do_nothing(),
            )
