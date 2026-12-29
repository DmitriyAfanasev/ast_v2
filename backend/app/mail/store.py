"""Транзакционное состояние почтового процесса в PostgreSQL."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import and_, case, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.dml import Update
from sqlalchemy.sql.elements import ColumnElement

from app.domain.calls import WorkHours
from app.domain.errors import EntityNotFound, InvalidListing, StateConflict
from app.domain.followups import OPEN_FEEDBACK_STATES, SAMARA, FollowupPolicy, replacement_requested
from app.domain.mail_thread import EmailSearchRequest
from app.domain.offer_calculation import OfferCalculation
from app.domain.seller_type import SellerType
from app.infra.models import (
    MailCursor,
    MailFeedback,
    MailMessage,
    MailPendingOutgoing,
    MailPendingReadFlag,
    MailPendingSentCopy,
    TelegramOutbox,
)
from app.mail.models import NO_OFFER_STATUS, MailDecision, MailRetryResult
from app.mail.notifications import is_service_message
from app.mail.reports import ReportRow, feedback_notification, notification
from app.mail.review import ListingPick, OfferBatch, ReviewGroups, review_groups
from app.mail.search_parameters import VehicleParameters
from app.quotes.links import resolve_link
from app.services.mailbox import IncomingMail
from app.services.offer_diagnostics import legacy_review_urls
from app.services.offer_progress import (
    OfferComparison,
    OfferStage,
    ProviderProgress,
    ProviderResults,
)

DELIVERY_UNKNOWN = "Отправка не подтверждена. Система проверит папку «Отправленные»."
SENT_CHECK_DELAY = timedelta(minutes=1)
_LEGACY_EMPTY_REPLY = "Подходящий автомобиль по текущей выборке объявлений не найден."


def pending_request() -> dict[str, object]:
    """Сбрасывает состояние попытки, оставляя выбор категории вызывающей стороне."""
    return {
        "status": "pending_processing",
        "processing_error": None,
        "selected_listing_url": None,
        "review_urls": None,
        "review_text": None,
        "review_groups": None,
        "manual_batch": None,
        "manual_pdfs": None,
        "processing_claim": None,
        "processing_stage": None,
        "search_providers": None,
        "search_results": None,
        "comparison": None,
        "search_summary": None,
        "extracted_parameters": None,
        "processing_started_at": None,
        "processing_finished_at": None,
        "search_started_at": None,
        "search_finished_at": None,
        "incoming_references": func.coalesce(MailMessage.incoming_references, ""),
        "updated_at": func.now(),
    }


def incoming_fields(message: IncomingMail) -> dict[str, object]:
    """Сохраняет текст и адресатов для последующей обработки письма."""
    return {
        "sender": message.sender,
        "subject": message.subject,
        "request_text": message.text,
        "incoming_participants": list(message.participants),
        "incoming_references": message.references,
        "incoming_automated": message.automated,
        "incoming_parse_error": message.parse_error,
    }


def ignored_fields(message: IncomingMail) -> dict[str, object]:
    """Оставляет обычные письма для проверки, очищает содержимое служебных."""
    fields = incoming_fields(message)
    if is_service_message(message.sender, message.subject, message.automated):
        fields = dict.fromkeys(fields)
        fields["incoming_automated"] = message.automated
    return fields


def search_end() -> ColumnElement[datetime | None]:
    """Возвращает момент завершения поиска для текущей заявки."""
    return case(
        (
            MailMessage.search_started_at.is_not(None),
            func.coalesce(MailMessage.search_finished_at, func.now()),
        )
    )


def finish_timing() -> dict[str, object]:
    """Возвращает общие поля времени завершения обработки и поиска."""
    return {
        "processing_finished_at": case(
            (MailMessage.processing_started_at.is_not(None), func.now())
        ),
        "search_finished_at": search_end(),
    }


@dataclass(frozen=True)
class OutgoingMail:
    """Содержит сохранённое письмо и условия повторной отправки после захвата."""

    message_id: str
    uid: int
    validity: int
    message: bytes
    attempts: int
    check_sent: bool
    resend_attempted: bool


@dataclass(frozen=True)
class ClaimedMail:
    """Содержит захваченное письмо, поколение ящика и токен владельца."""

    message: IncomingMail
    validity: int
    token: UUID
    confirmed_request: bool = False
    selected_listing_url: str | None = None
    batch: OfferBatch | None = None
    documents: tuple[bytes, ...] = ()


class MailStore:
    """Хранит курсор, письма и отложенные действия почтового ящика."""

    def __init__(
        self,
        session: AsyncSession,
        mailbox: str,
        reports_chat: str = "",
        work_hours: WorkHours = WorkHours(),
        call_reminders_enabled: bool = False,
        followups: FollowupPolicy = FollowupPolicy(),
    ) -> None:
        """Принимает сессию БД и нормализованный адрес ящика."""
        self.session = session
        self.mailbox = mailbox.strip().casefold()
        self.reports_chat = reports_chat
        self.work_hours = work_hours
        self.call_reminders_enabled = call_reminders_enabled
        self.followups = followups
        if not self.mailbox:
            raise ValueError("Не настроен MAIL_ADDRESS")

    def _notify(
        self,
        row: ReportRow,
        *,
        recipients: tuple[str, ...] = (),
        reason: str | None = None,
        sender: str | None = None,
        pdf_message_id: str | None = None,
    ) -> None:
        """Ставит уведомление в очередь в транзакции результата обработки."""
        if self.reports_chat:
            parts = notification(
                row,
                recipients=recipients,
                reason=reason,
                sender=sender,
                with_pdf=pdf_message_id is not None,
            )
            self.session.add(
                TelegramOutbox(
                    mailbox=self.mailbox,
                    chat_id=self.reports_chat,
                    parts=parts,
                    pdf_message_id=pdf_message_id,
                ),
            )

    def message_filter(
        self,
        model: Any,
        message_id: str,
    ) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
        """Возвращает условия выборки строки ящика по идентификатору письма."""
        return (model.mailbox == self.mailbox, model.message_id == message_id)

    async def ensure_cursor(self) -> None:
        """Создаёт отсутствующий курсор ящика без изменения существующего."""
        async with self.session.begin():
            await self.session.execute(
                insert(MailCursor).values(mailbox=self.mailbox).on_conflict_do_nothing()
            )

    async def cursor(self) -> tuple[int | None, int | None]:
        """Возвращает UIDVALIDITY и последний обработанный UID."""
        async with self.session.begin():
            row = await self.session.get(MailCursor, self.mailbox)
            if row is None:
                raise RuntimeError("Курсор почтового ящика не инициализирован")
            return row.validity, row.uid

    async def initialize_cursor(self, validity: int, uid: int) -> None:
        """Запоминает начальное поколение и UID пустого ящика."""
        async with self.session.begin():
            await self.session.execute(
                update(MailCursor)
                .where(MailCursor.mailbox == self.mailbox, MailCursor.validity.is_(None))
                .values(validity=validity, uid=uid)
            )

    async def ingest(self, validity: int, messages: Sequence[IncomingMail]) -> None:
        """Сохраняет новые письма и сдвигает курсор в одной транзакции."""
        if not messages:
            return
        async with self.session.begin():
            feedback_ids = await self._receive_feedback(messages, validity)
            incoming = [
                {
                    "mailbox": self.mailbox,
                    "message_id": message.message_id,
                    "uid": message.uid,
                    "validity": validity,
                    "status": "ignored_other" if message.message_id in feedback_ids else "pending_processing",
                    "category": "other" if message.message_id in feedback_ids else None,
                    **incoming_fields(message),
                    "received_at": message.received_at or datetime.now(UTC),
                    "received_at_source": "imap" if message.received_at else "observed",
                }
                for message in messages
                if message.sender.strip().casefold() != self.mailbox
            ]
            if incoming:
                await self.session.execute(
                    insert(MailMessage).values(incoming).on_conflict_do_nothing()
                )
            cursor = await self.session.scalar(
                update(MailCursor)
                .where(MailCursor.mailbox == self.mailbox, MailCursor.validity == validity)
                .values(uid=func.greatest(MailCursor.uid, max(message.uid for message in messages)))
                .returning(MailCursor.uid)
            )
            if cursor is None:
                raise RuntimeError("IMAP UIDVALIDITY changed while saving mail")

    def _feedback_match(
        self,
        message: IncomingMail,
        validity: int,
    ) -> ColumnElement[bool] | None:
        """Сопоставляет точные ссылки, при их отсутствии ищет возможный ответ для проверки."""
        f, m = MailFeedback, MailMessage
        references = message.references.split()
        enabled = self.followups.enabled(self.mailbox)
        if references:
            match = or_(
                f.offer_id.in_(references),
                f.followup_id.in_(references),
                f.first_id.in_(references),
                f.second_id.in_(references),
            )
            return or_(match, f.request_id.in_(references)) if enabled else match
        if enabled and message.subject and not message.delivery_failure:
            subject = message.subject.lower()
            return and_(
                func.lower(m.subject).in_([subject, subject.removeprefix("re: ").strip()]),
                m.uid < message.uid,
                m.validity == validity,
            )
        return None

    async def _receive_feedback(
        self,
        messages: Sequence[IncomingMail],
        validity: int,
    ) -> set[str]:
        """Связывает ответы с цепочкой КП и ставит уведомления в текущей транзакции."""
        handled: set[str] = set()
        f, m = MailFeedback, MailMessage
        for message in messages:
            if message.sender.strip().casefold() == self.mailbox:
                continue
            service = is_service_message(
                message.sender,
                message.subject,
                message.automated,
            )
            if service and not message.delivery_failure:
                continue
            references = message.references.split()
            match = self._feedback_match(message, validity)
            if match is None:
                continue
            entries = (
                await self.session.execute(
                    select(f, m.sender, m.sent_at, m.subject, m.request_text)
                    .join(m, (m.mailbox == f.mailbox) & (m.message_id == f.request_id))
                    .where(f.mailbox == self.mailbox, match)
                    .with_for_update(of=f)
                    .execution_options(populate_existing=True),
                )
            ).all()
            for entry, sender, sent, original_subject, body in entries:
                if message.message_id == entry.request_id:
                    continue
                original = EmailSearchRequest(original_subject or "", body or "")
                tracked = entry.first_id is not None or (
                    self.followups.since is not None
                    and sent is not None
                    and sent.astimezone(SAMARA).date() >= self.followups.since
                    and self.followups.accepts(
                        self.mailbox,
                        sender or "",
                        original_subject or "",
                        body or "",
                    )
                )
                if tracked:
                    recipient = self.followups.recipient(sender or "", original)
                    if not references:
                        if message.sender.casefold() not in ((sender or "").casefold(), recipient):
                            continue
                        # Одинаковая тема без заголовков ветки недостаточна для пересылки ответа.
                        if not entry.stop_reason:
                            entry.stop_reason = "review"
                            entry.stopped_at = message.received_at or datetime.now(UTC)
                            entry.followup_error = "Возможный ответ без номера ветки"
                            entry.error_at = entry.stopped_at
                        continue
                    self._record_answer(entry, message, recipient or sender or "", original)
                    if (
                        entry.first_id in references
                        or entry.second_id in references
                        or entry.answer_at and entry.offer_id in references
                    ):
                        handled.add(message.message_id)
                elif entry.offer_id not in references and entry.followup_id not in references:
                    continue
                if message.delivery_failure:
                    continue
                if entry.followup_id and entry.followup_id in references:
                    handled.add(message.message_id)
                    if entry.response_id is None:
                        entry.response_id = message.message_id
                        if self.reports_chat:
                            self.session.add(
                                TelegramOutbox(
                                    mailbox=self.mailbox,
                                    chat_id=self.reports_chat,
                                    parts=feedback_notification(message, original.manager_email()),
                                    reply_to_request_id=entry.request_id,
                                )
                            )
                elif entry.state == "pending":
                    entry.state = "cancelled"
                elif entry.state in OPEN_FEEDBACK_STATES:
                    if entry.state == "list_sending":
                        entry.followup_error = None
                        entry.error_at = None
                    entry.state = "cancelled"
                    entry.response_id = message.message_id
                    entry.call_dirty = entry.call_message_id is not None
                    entry.updated_at = datetime.now(UTC)
        return handled

    def _record_answer(
        self,
        entry: MailFeedback,
        message: IncomingMail,
        sender: str,
        original: EmailSearchRequest,
    ) -> None:
        """Останавливает касания, отдельно учитывает недоставку и ответы исходного получателя."""
        now = message.received_at or datetime.now(UTC)
        if message.delivery_failure:
            entry.stop_reason = "bounce"
            entry.stopped_at = now
            return
        if message.sender.casefold() != sender.casefold():
            if not entry.stop_reason:
                entry.stop_reason = "foreign"
                entry.stopped_at = now
            return
        body = EmailSearchRequest(message.subject, message.text).customer_reply().text
        if replacement_requested(body) and not entry.replacement_at:
            entry.replacement_at = now
        if entry.answer_at:
            return
        entry.answer_at = now
        if not entry.stop_reason:
            entry.stop_reason = "answered"
            entry.stopped_at = now
        if self.reports_chat and not entry.followup_id:
            self.session.add(
                TelegramOutbox(
                    mailbox=self.mailbox,
                    chat_id=self.reports_chat,
                    parts=feedback_notification(message, original.manager_email()),
                    reply_to_request_id=entry.request_id,
                )
            )

    def _missing_content(self, validity: int) -> ColumnElement[bool]:
        """Находит старые записи, очищенные до появления ручного пересмотра."""
        return and_(
            MailMessage.mailbox == self.mailbox,
            MailMessage.validity == validity,
            MailMessage.status == "ignored_other",
            MailMessage.category == "other",
            MailMessage.sender.is_(None),
            MailMessage.incoming_automated.is_(None),
        )

    async def missing_uids(self, validity: int, before: int | None) -> list[int]:
        """Читает до 20 UID для восстановления, начиная с последних писем."""
        query = select(MailMessage.uid).where(self._missing_content(validity))
        if before is not None:
            query = query.where(MailMessage.uid < before)
        async with self.session.begin():
            uids = await self.session.scalars(query.order_by(MailMessage.uid.desc()).limit(20))
            return list(uids)

    async def restore_ignored(self, validity: int, messages: Sequence[IncomingMail]) -> None:
        """Восстанавливает совпавшие UID и Message-ID без изменения очереди и курсора."""
        async with self.session.begin():
            for message in messages:
                if message.parse_error or message.sender.strip().casefold() == self.mailbox:
                    continue
                await self.session.execute(
                    update(MailMessage)
                    .where(
                        self._missing_content(validity),
                        MailMessage.uid == message.uid,
                        MailMessage.message_id == message.message_id,
                    )
                    .values(**ignored_fields(message), updated_at=func.now()),
                )

    async def recover_processing(self, validity: int) -> None:
        """Возвращает прерванные заявки в очередь или помечает требующими проверки."""
        async with self.session.begin():
            interrupted = (
                MailMessage.mailbox == self.mailbox,
                MailMessage.status == "processing",
            )
            await self.session.execute(
                update(MailMessage)
                .where(
                    *interrupted,
                    MailMessage.validity == validity,
                    MailMessage.incoming_references.is_not(None),
                )
                .values(
                    status="pending_processing",
                    processing_claim=None,
                    processing_stage=None,
                    search_providers=None,
                    search_results=None,
                    processing_started_at=None,
                    processing_finished_at=None,
                    search_started_at=None,
                    search_finished_at=None,
                    updated_at=func.now(),
                )
            )
            await self.session.execute(
                update(MailMessage)
                .where(*interrupted)
                .values(
                    status="failed_or_delivery_unknown",
                    processing_claim=None,
                    processing_error="Обработка письма прервана. Требуется ручная проверка.",
                    updated_at=func.now(),
                    **finish_timing(),
                )
            )

    def has_outgoing(self) -> ColumnElement[bool]:
        """Проверяет наличие исходящего письма для строки заявки в текущем ящике."""
        return (
            select(MailPendingOutgoing.message_id)
            .where(
                MailPendingOutgoing.mailbox == self.mailbox,
                MailPendingOutgoing.message_id == MailMessage.message_id,
            )
            .exists()
        )

    def unanswered(self) -> ColumnElement[bool]:
        """Разрешает новую обработку, пока нет ответа или попытки его доставки."""
        return and_(
            MailMessage.sent_at.is_(None),
            MailMessage.response_text.is_(None),
            MailMessage.response_has_pdf.is_not(True),
            MailMessage.response_pdf.is_(None),
            ~self.has_outgoing(),
        )

    async def cancel_request(self, message_id: str) -> None:
        """Атомарно отзывает захват до отправки и сохраняет историю при повторной отмене."""
        target = self.message_filter(MailMessage, message_id)
        async with self.session.begin():
            cancelled = await self.session.scalar(
                update(MailMessage)
                .where(
                    *target,
                    MailMessage.status.in_(("pending_processing", "processing")),
                    ~self.has_outgoing(),
                )
                .values(
                    status="cancelled",
                    manual_batch=None,
                    manual_pdfs=None,
                    processing_claim=None,
                    processing_stage=None,
                    search_providers=None,
                    search_results=None,
                    updated_at=func.now(),
                    **finish_timing(),
                )
                .returning(MailMessage.message_id),
            )
            if cancelled is not None:
                return
            current = await self.session.scalar(select(MailMessage.status).where(*target))
            if current is None:
                raise EntityNotFound("Заявка не найдена")
            if current != "cancelled":
                raise StateConflict("Обработка заявки уже завершена. Отменить поиск нельзя.")

    async def is_cancelled(self, message_id: str) -> bool:
        """Читает признак отмены в отдельной короткой транзакции воркера."""
        async with self.session.begin():
            current = await self.session.scalar(
                select(MailMessage.status).where(*self.message_filter(MailMessage, message_id)),
            )
            return current == "cancelled"

    async def _schedule_read(self, validity: int, uid: int) -> None:
        """Ставит отметку прочтения в очередь текущей транзакции."""
        await self.session.execute(
            insert(MailPendingReadFlag)
            .values(mailbox=self.mailbox, validity=validity, uid=uid)
            .on_conflict_do_nothing()
        )

    async def decide(self, message_id: str, category: MailDecision) -> None:
        """Атомарно подтверждает тип письма или возвращает пропущенное в очередь один раз."""
        target = self.message_filter(MailMessage, message_id)
        async with self.session.begin():
            cursor = await self.session.get(MailCursor, self.mailbox)
            if cursor is None or cursor.validity is None:
                raise StateConflict("Почтовый ящик ещё не готов к обработке.")
            eligible = and_(
                MailMessage.status == "classification_uncertain",
                MailMessage.category == "uncertain",
            )
            if category == MailDecision.REQUEST:
                eligible = or_(
                    eligible,
                    and_(MailMessage.status == "ignored_other", MailMessage.category == "other"),
                )
            change = update(MailMessage).where(
                *target,
                MailMessage.validity == cursor.validity,
                eligible,
                MailMessage.incoming_automated.is_not(True),
                MailMessage.incoming_parse_error.is_not(True),
                self.unanswered(),
            )
            if category == MailDecision.REQUEST:
                change = change.where(
                    MailMessage.request_text.regexp_match(r"\S"),
                    MailMessage.sender.regexp_match(r"\S"),
                ).values(category="request", **pending_request())
            else:
                change = change.values(
                    category="other",
                    status="ignored_other",
                    processing_error=None,
                    processing_stage=None,
                    updated_at=func.now(),
                )
            uid = await self.session.scalar(change.returning(MailMessage.uid))
            if uid is None:
                existing = await self.session.scalar(select(MailMessage.status).where(*target))
                if existing is None:
                    raise EntityNotFound("Письмо не найдено.")
                if existing not in ("classification_uncertain", "ignored_other"):
                    raise StateConflict("Тип письма уже определён.")
                raise StateConflict("Проверьте ящик, отправителя, текст письма и наличие ответа.")
            await self.session.execute(
                delete(MailPendingReadFlag).where(
                    MailPendingReadFlag.mailbox == self.mailbox,
                    MailPendingReadFlag.validity == cursor.validity,
                    MailPendingReadFlag.uid == uid,
                ),
            )

    async def _lock_review(self, message_id: str) -> MailMessage:
        """Блокирует доступную для выбора заявку до завершения текущей транзакции."""
        target = self.message_filter(MailMessage, message_id)
        cursor = await self.session.get(MailCursor, self.mailbox)
        if cursor is None or cursor.validity is None:
            raise StateConflict("Почтовый ящик недоступен.")
        row = await self.session.scalar(
            select(MailMessage)
            .where(
                *target,
                MailMessage.validity == cursor.validity,
                MailMessage.category == "request",
                MailMessage.sender.regexp_match(r"\S"),
                or_(
                    MailMessage.status == NO_OFFER_STATUS,
                    and_(MailMessage.status == "cancelled", MailMessage.review_text.is_not(None)),
                ),
                self.unanswered(),
            )
            .with_for_update()
            .execution_options(populate_existing=True),
        )
        if row is None:
            if await self.session.scalar(select(MailMessage.status).where(*target)) is None:
                raise EntityNotFound("Заявка не найдена")
            raise StateConflict("Выбор недоступен. Проверьте статус заявки и ответа.")
        return row

    @staticmethod
    def _schedule_choice(row: MailMessage) -> None:
        """Начинает попытку без удаления прежней выдачи и адресатов."""
        row.review_text = row.review_text or row.processing_error
        row.processing_error = None
        row.status = "pending_processing"
        row.processing_claim = None
        row.processing_stage = None
        row.processing_started_at = row.processing_finished_at = None
        row.incoming_references = row.incoming_references or ""
        row.updated_at = func.now()

    async def select_listing(self, message_id: str, url: str) -> None:
        """Поддерживает прежнее подтверждение одной ссылки без замены готового черновика."""
        async with self.session.begin():
            row = await self._lock_review(message_id)
            if row.manual_batch:
                raise StateConflict("По заявке уже подготовлено КП. Обновите историю.")
            urls = row.review_urls
            if urls is None:
                urls = legacy_review_urls(row.review_text or row.processing_error or "")
            if url not in urls:
                raise StateConflict("Объявления нет среди просмотренных по этой заявке.")
            try:
                _, canonical = resolve_link(url)
            except InvalidListing as exc:
                raise StateConflict("Ссылка не ведёт на поддерживаемую карточку.") from exc
            row.review_urls = urls
            row.selected_listing_url = canonical
            self._schedule_choice(row)

    async def preview_listings(self, message_id: str, picks: list[ListingPick]) -> None:
        """Заказывает расчёт выбранных вариантов без разрешения на отправку."""
        async with self.session.begin():
            row = await self._lock_review(message_id)
            groups = review_groups(
                row.review_groups, row.review_text or row.processing_error or "",
                row.review_urls, row.request_text or "",
            )
            batch = groups.select(picks)
            row.manual_batch = batch.model_dump_json()
            row.manual_pdfs = None
            row.selected_listing_url = None
            self._schedule_choice(row)

    async def save_preview(
        self,
        claim: ClaimedMail,
        batch: OfferBatch,
        documents: list[bytes],
    ) -> None:
        """Фиксирует все расчёты и PDF одним обновлением без создания исходящего письма."""
        if len(documents) != len(batch.picks) or len(documents) != len(batch.prices):
            raise StateConflict("Состав КП изменился при подготовке.")
        async with self.session.begin():
            await self.session.execute(
                self.processing_update(claim).values(
                    status=NO_OFFER_STATUS, processing_claim=None, processing_stage=None,
                    manual_batch=batch.model_dump_json(), manual_pdfs=documents,
                    updated_at=func.now(), **finish_timing(),
                ),
            )

    async def confirm_preview(self, message_id: str, preview_id: UUID) -> None:
        """Разрешает отправить только текущую версию подготовленных файлов и только один раз."""
        async with self.session.begin():
            row = await self._lock_review(message_id)
            if not row.manual_batch or not row.manual_pdfs or row.status != NO_OFFER_STATUS:
                raise StateConflict("Нет готового КП для отправки.")
            batch = OfferBatch.model_validate_json(row.manual_batch)
            if batch.id != preview_id or len(batch.prices) != len(row.manual_pdfs):
                raise StateConflict("Расчёт изменился. Обновите историю и проверьте цены.")
            self._schedule_choice(row)

    async def retry_failed_request(self, message_id: str) -> MailRetryResult:
        """Повторяет поиск или прерванную классификацию, не подтверждая тип письма за оператора."""
        async with self.session.begin():
            cursor = await self.session.get(MailCursor, self.mailbox)
            if cursor is None or cursor.validity is None:
                return MailRetryResult.MAILBOX_UNAVAILABLE

            updated_id = await self.session.scalar(
                update(MailMessage)
                .where(
                    MailMessage.mailbox == self.mailbox,
                    MailMessage.message_id == message_id,
                    MailMessage.validity == cursor.validity,
                    or_(
                        and_(
                            MailMessage.category == "request",
                            MailMessage.status.in_(("failed_or_delivery_unknown", NO_OFFER_STATUS)),
                        ),
                        and_(
                            MailMessage.status == "failed_or_delivery_unknown",
                            MailMessage.category.is_(None),
                            MailMessage.processing_stage == OfferStage.CLASSIFYING,
                            MailMessage.processing_error != "",
                            MailMessage.search_started_at.is_(None),
                            MailMessage.sender.regexp_match(r"\S"),
                        ),
                    ),
                    MailMessage.request_text.regexp_match(r"\S"),
                    self.unanswered(),
                )
                .values(**pending_request())
                .returning(MailMessage.message_id)
            )
            if updated_id is not None:
                return MailRetryResult.QUEUED

            existing = await self.session.get(MailMessage, (self.mailbox, message_id))
            if existing is None:
                return MailRetryResult.NOT_FOUND
            if existing.validity != cursor.validity:
                return MailRetryResult.MAILBOX_CHANGED
            return MailRetryResult.NOT_RETRYABLE

    async def claim_message(self, validity: int) -> ClaimedMail | None:
        """Захватывает одно ожидающее письмо с пропуском занятых строк."""
        async with self.session.begin():
            row = await self.session.scalar(
                select(MailMessage)
                .where(
                    MailMessage.mailbox == self.mailbox,
                    MailMessage.validity == validity,
                    MailMessage.status == "pending_processing",
                )
                .order_by(MailMessage.uid, MailMessage.message_id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if row is None:
                return None
            token = uuid4()
            row.status = "processing"
            row.processing_claim = token
            confirmed = row.category == "request"
            row.processing_stage = (
                OfferStage.EXTRACTING_REQUEST if confirmed else OfferStage.CLASSIFYING
            )
            if row.selected_listing_url or row.manual_batch:
                row.processing_stage = OfferStage.LOADING_LISTINGS
            if row.manual_pdfs:
                row.processing_stage = OfferStage.PREPARING_REPLY
            row.processing_started_at = func.now()
            row.updated_at = func.now()
            message = IncomingMail(
                uid=row.uid,
                sender=row.sender or "",
                subject=row.subject or "",
                message_id=row.message_id,
                text=row.request_text or "",
                automated=bool(row.incoming_automated),
                parse_error=bool(row.incoming_parse_error),
                references=row.incoming_references or "",
                participants=tuple(row.incoming_participants or ()),
                received_at=row.received_at,
            )
            return ClaimedMail(
                message, validity, token, confirmed_request=confirmed,
                selected_listing_url=row.selected_listing_url,
                batch=(
                    OfferBatch.model_validate_json(row.manual_batch) if row.manual_batch else None
                ),
                documents=tuple(row.manual_pdfs or ()),
            )

    def processing_update(self, claim: ClaimedMail) -> Update:
        """Строит обновление только для действующего захвата письма."""
        return update(MailMessage).where(
            *self.message_filter(MailMessage, claim.message.message_id),
            MailMessage.status == "processing",
            MailMessage.processing_claim == claim.token,
        )

    async def set_category(self, claim: ClaimedMail, category: str) -> None:
        """Сохраняет категорию обращения действующего захвата."""
        async with self.session.begin():
            await self.session.execute(
                self.processing_update(claim).values(category=category, updated_at=func.now())
            )

    async def save_parameters(
        self,
        claim: ClaimedMail,
        parameters: list[VehicleParameters | None],
    ) -> None:
        """Заменяет параметры только текущей попытки до начала поиска на площадках."""
        async with self.session.begin():
            await self.session.execute(
                self.processing_update(claim).values(extracted_parameters=parameters),
            )

    async def set_progress(
        self,
        claim: ClaimedMail,
        stage: OfferStage,
        providers: ProviderProgress | None = None,
        search_results: ProviderResults | None = None,
        *,
        next_vehicle: bool = False,
    ) -> None:
        """Сохраняет этап обработки и статусы площадок."""
        values: dict[str, object] = {"processing_stage": stage, "updated_at": func.now()}
        if stage == OfferStage.EXTRACTING_REQUEST:
            values["extracted_parameters"] = None
        if providers is not None:
            values["search_providers"] = providers
        if search_results is not None:
            values["search_results"] = search_results
        if stage == OfferStage.SEARCHING:
            values["search_started_at"] = func.coalesce(MailMessage.search_started_at, func.now())
            if next_vehicle:
                values["search_finished_at"] = None
        if stage in (OfferStage.PREPARING_PHOTOS, OfferStage.PREPARING_REPLY):
            values["search_finished_at"] = search_end()
        async with self.session.begin():
            await self.session.execute(self.processing_update(claim).values(**values))

    async def finish_message(
        self,
        claim: ClaimedMail,
        status: str,
        *,
        processing_error: str | None = None,
        search_summary: str = "",
        notification_reason: str | None = None,
        review_urls: list[str] | None = None,
        groups: ReviewGroups | None = None,
        comparison: OfferComparison | None = None,
    ) -> None:
        """Завершает обработку письма, сохраняя статус и уведомление при необходимости."""
        async with self.session.begin():
            values: dict[str, object] = {
                "status": status,
                "processing_error": processing_error,
                "search_summary": search_summary or None,
                "processing_claim": None,
                "incoming_references": None,
                "incoming_automated": None,
                "incoming_parse_error": None,
                "updated_at": func.now(),
                **finish_timing(),
            }
            if comparison is not None:
                values["comparison"] = comparison
            if review_urls is not None:
                values["review_urls"] = review_urls
            if groups is not None:
                values["review_groups"] = groups.model_dump_json()
            if (claim.selected_listing_url or claim.batch) and status == NO_OFFER_STATUS:
                values["processing_error"] = (
                    f"КП не отправлено. {processing_error}"
                )
                values["search_summary"] = MailMessage.search_summary
                values["selected_listing_url"] = None
                values["manual_batch"] = None
                values["manual_pdfs"] = None
            if status == "ignored_other":
                values.update(ignored_fields(claim.message))
            elif status == "classification_uncertain":
                values["incoming_references"] = claim.message.references
            result = await self.session.execute(
                self.processing_update(claim)
                .values(**values)
                .returning(MailMessage.search_providers),
            )
            updated = result.one_or_none()
            if updated is None:
                return
            if status in (NO_OFFER_STATUS, "failed_or_delivery_unknown"):
                message = claim.message
                self._notify(
                    ReportRow(
                        message.uid,
                        message.subject,
                        status,
                        search_providers=updated[0],
                        search_summary=search_summary,
                        manager_email=EmailSearchRequest(message.subject, message.text).manager_email(),
                    ),
                    reason=notification_reason or processing_error,
                    sender=message.sender,
                )

    async def queue_reply(
        self,
        claim: ClaimedMail,
        raw: bytes,
        text: str,
        pdf: bytes | None,
        *,
        listing_url: str | None = None,
        vehicle: str | None = None,
        price_rub: Decimal | None = None,
        listing_price_rub: Decimal | None = None,
        listing_city: str | None = None,
        seller_type: SellerType | None = None,
        calculation: OfferCalculation | None = None,
        search_summary: str = "",
        comparison: OfferComparison | None = None,
    ) -> None:
        """Атомарно сохраняет ответ и исходящее письмо для отправки."""
        async with self.session.begin():
            if claim.batch or claim.selected_listing_url:
                comparison = await self._manual_comparison(claim, listing_url, price_rub)
            message_id = await self.session.scalar(
                self.processing_update(claim)
                .values(
                    status="queued",
                    comparison=comparison,
                    processing_error=None,
                    selected_listing_url=None,
                    review_urls=None,
                    review_text=None,
                    review_groups=None,
                    manual_batch=None,
                    manual_pdfs=None,
                    processing_claim=None,
                    incoming_references=None,
                    incoming_participants=None,
                    incoming_automated=None,
                    incoming_parse_error=None,
                    response_text=text,
                    response_has_pdf=pdf is not None,
                    response_pdf=pdf,
                    listing_url=listing_url,
                    offer_vehicle=vehicle,
                    offer_price_rub=calculation.total_rub if calculation else price_rub,
                    listing_price_rub=(
                        calculation.listing_price_rub if calculation else listing_price_rub
                    ),
                    markup_rub=calculation.markup_rub if calculation else None,
                    vat_status=calculation.vat_status if calculation else None,
                    applied_vat_rate=calculation.applied_vat_rate if calculation else None,
                    added_vat_rub=calculation.added_vat_rub if calculation else None,
                    listing_city=listing_city,
                    seller_type=seller_type,
                    search_summary=(
                        MailMessage.search_summary if claim.selected_listing_url
                        else search_summary or None
                    ),
                    updated_at=func.now(),
                    **finish_timing(),
                )
                .returning(MailMessage.message_id)
            )
            if message_id is not None:
                self.session.add(
                    MailPendingOutgoing(
                        mailbox=self.mailbox,
                        message_id=message_id,
                        uid=claim.message.uid,
                        validity=claim.validity,
                        message=raw,
                        state="queued",
                    )
                )

    async def _manual_comparison(
        self,
        claim: ClaimedMail,
        listing_url: str | None,
        price_rub: Decimal | None,
    ) -> OfferComparison | None:
        """Отмечает подтверждённые вручную КП в сохранённой выдаче той же заявки."""
        snapshot = await self.session.scalar(
            select(MailMessage.comparison).where(
                *self.message_filter(MailMessage, claim.message.message_id),
                MailMessage.processing_claim == claim.token,
            ),
        )
        if not snapshot:
            return None
        prices = {listing_url: price_rub} if listing_url else {}
        if claim.batch:
            prices.update(
                (pick.url, price.calculation.total_rub)
                for pick, price in zip(claim.batch.picks, claim.batch.prices, strict=True)
            )
        for item in snapshot["listings"]:
            url = item["url"]
            if url and url in prices:
                item["selected"] = True
                item["reason"] = None
                if prices[url] is not None:
                    item["offer_rub"] = str(prices[url])
        return snapshot

    def _outgoing_due(self) -> ColumnElement[bool]:
        """Разрешает сверку только для сохранённых КП текущего поколения без отметки отправки."""
        p, m = MailPendingOutgoing, MailMessage
        eligible = (
            select(m.message_id)
            .join(MailCursor, MailCursor.mailbox == m.mailbox)
            .where(
                m.mailbox == p.mailbox,
                m.message_id == p.message_id,
                m.uid == p.uid,
                m.validity == p.validity,
                MailCursor.validity == p.validity,
                m.status == "failed_or_delivery_unknown",
                m.sent_at.is_(None),
                m.response_has_pdf.is_(True),
            )
            .exists()
        )
        return and_(
            p.mailbox == self.mailbox,
            p.next_attempt <= func.now(),
            p.manual_review.is_(False),
            or_(p.state == "queued", and_(p.state == "unknown", eligible)),
        )

    async def due_outgoing(self) -> Sequence[RowMapping]:
        """Возвращает готовые к отправке или сверке письма в порядке очереди."""
        async with self.session.begin():
            return (
                (
                    await self.session.execute(
                        select(MailPendingOutgoing.message_id)
                        .where(self._outgoing_due())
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

    async def claim_outgoing(self, message_id: str) -> OutgoingMail | None:
        """Захватывает письмо для SMTP или проверки, не удерживая блокировку на время сети."""
        async with self.session.begin():
            row = await self.session.scalar(
                select(MailPendingOutgoing)
                .where(self._outgoing_due(), MailPendingOutgoing.message_id == message_id)
                .with_for_update(skip_locked=True),
            )
            if row is None:
                return None
            entry = OutgoingMail(
                message_id,
                row.uid,
                row.validity,
                bytes(row.message),
                row.attempts,
                row.state == "unknown",
                row.resend_attempted,
            )
            row.state = "sending"
            if not entry.check_sent and await self._cancel_legacy_empty_reply(message_id):
                return None
            return entry

    async def reserve_resend(self, message_id: str) -> bool:
        """Фиксирует единственный повтор до вызова SMTP, в том числе на случай перезапуска."""
        async with self.session.begin():
            reserved = await self.session.scalar(
                update(MailPendingOutgoing)
                .where(
                    *self.message_filter(MailPendingOutgoing, message_id),
                    MailPendingOutgoing.state == "sending",
                    MailPendingOutgoing.resend_attempted.is_(False),
                )
                .values(resend_attempted=True)
                .returning(MailPendingOutgoing.message_id),
            )
            return reserved is not None

    async def _cancel_legacy_empty_reply(self, message_id: str) -> bool:
        """Переносит ещё не отправленный ответ без КП в историю для проверки."""
        cancelled = await self.session.scalar(
            update(MailMessage)
            .where(
                *self.message_filter(MailMessage, message_id),
                MailMessage.status == "queued",
                MailMessage.category == "request",
                MailMessage.response_has_pdf.is_(False),
                MailMessage.response_text.startswith(_LEGACY_EMPTY_REPLY, autoescape=True),
            )
            .values(
                status=NO_OFFER_STATUS,
                processing_error="Ранее поиск завершился без КП. Повторите поиск, чтобы увидеть причины.",
                response_text=None,
                response_has_pdf=None,
                updated_at=func.now(),
            )
            .returning(MailMessage.message_id)
        )
        if cancelled is None:
            return False
        await self.session.execute(
            delete(MailPendingOutgoing).where(
                *self.message_filter(MailPendingOutgoing, message_id),
                MailPendingOutgoing.state == "sending",
            )
        )
        return True

    async def retry_outgoing(self, entry: OutgoingMail, delay: int) -> None:
        """Откладывает отправку на delay секунд, сохраняя требование сверки после обрыва."""
        async with self.session.begin():
            await self.session.execute(
                update(MailPendingOutgoing)
                .where(
                    *self.message_filter(MailPendingOutgoing, entry.message_id),
                    MailPendingOutgoing.state == "sending",
                )
                .values(
                    state="unknown" if entry.check_sent else "queued",
                    resend_attempted=False,
                    attempts=entry.attempts + 1,
                    next_attempt=func.now() + timedelta(seconds=delay),
                )
            )

    async def unknown_outgoing(self, message_id: str, *, manual_reason: str | None = None) -> None:
        """Откладывает сверку на время индексации IMAP либо останавливает автоповтор."""
        async with self.session.begin():
            changed = await self.session.scalar(
                update(MailPendingOutgoing)
                .where(
                    *self.message_filter(MailPendingOutgoing, message_id),
                    MailPendingOutgoing.state == "sending",
                )
                .values(
                    state="unknown",
                    manual_review=manual_reason is not None,
                    next_attempt=func.now() + SENT_CHECK_DELAY,
                )
                .returning(MailPendingOutgoing.message_id),
            )
            if changed is None:
                raise StateConflict("Состояние отправки изменилось при проверке доставки")
            result = await self.session.execute(
                update(MailMessage)
                .where(*self.message_filter(MailMessage, message_id))
                .values(
                    status="failed_or_delivery_unknown",
                    processing_error=manual_reason or DELIVERY_UNKNOWN,
                    updated_at=func.now(),
                )
                .returning(
                    MailMessage.uid,
                    MailMessage.subject,
                    MailMessage.request_text,
                    MailMessage.response_has_pdf,
                    MailMessage.offer_vehicle,
                    MailMessage.offer_price_rub,
                    MailMessage.listing_url,
                    MailMessage.listing_price_rub,
                    MailMessage.listing_city,
                ),
            )
            if manual_reason and (row := result.one_or_none()):
                self._notify(
                    ReportRow(
                        row.uid,
                        row.subject,
                        "delivery_unknown",
                        row.offer_vehicle,
                        row.offer_price_rub,
                        row.listing_url,
                        listing_price_rub=row.listing_price_rub,
                        listing_city=row.listing_city,
                        manager_email=EmailSearchRequest(
                            row.subject or "", row.request_text or "",
                        ).manager_email(),
                    ),
                    reason=manual_reason,
                    pdf_message_id=message_id if row.response_has_pdf else None,
                )

    async def sent_outgoing(
        self,
        message_id: str,
        uid: int,
        validity: int,
        outgoing_id: str,
        raw: bytes | None,
        recipients: tuple[str, ...] = (),
    ) -> None:
        """Фиксирует отправку и прочтение, пропуская архивацию найденного в IMAP ответа."""
        async with self.session.begin():
            pending = await self.session.scalar(
                select(MailPendingOutgoing)
                .where(
                    *self.message_filter(MailPendingOutgoing, message_id),
                    MailPendingOutgoing.state == "sending",
                )
                .with_for_update()
            )
            if not pending:
                raise RuntimeError("Состояние отправки изменилось; требуется ручная проверка")
            result = await self.session.execute(
                update(MailMessage)
                .where(*self.message_filter(MailMessage, message_id))
                .values(
                    status="sent",
                    processing_error=None,
                    sent_at=func.now(),
                    updated_at=func.now(),
                )
                .returning(
                    MailMessage.subject,
                    MailMessage.request_text,
                    MailMessage.offer_vehicle,
                    MailMessage.offer_price_rub,
                    MailMessage.listing_url,
                    MailMessage.listing_price_rub,
                    MailMessage.listing_city,
                    MailMessage.search_providers,
                    MailMessage.search_summary,
                    MailMessage.response_has_pdf,
                ),
            )
            if (sent := result.one_or_none()) and sent.response_has_pdf:
                now = datetime.now(UTC)
                # Для кнопки «Взять в работу» нужна связь с сообщением даже без звонка.
                schedule_call = self.call_reminders_enabled and not self.followups.enabled(self.mailbox)
                await self.session.execute(
                    insert(MailFeedback).values(
                        mailbox=self.mailbox,
                        request_id=message_id,
                        offer_id=outgoing_id,
                        due_at=self.work_hours.due(now) if schedule_call else now,
                        state="call_pending" if schedule_call else "claim_only",
                        call_chat=self.reports_chat or None,
                    ).on_conflict_do_nothing(),
                )
                self._notify(
                    ReportRow(
                        uid,
                        sent.subject,
                        "sent",
                        sent.offer_vehicle,
                        sent.offer_price_rub,
                        sent.listing_url,
                        listing_price_rub=sent.listing_price_rub,
                        listing_city=sent.listing_city,
                        search_providers=sent.search_providers,
                        search_summary=sent.search_summary,
                        manager_email=EmailSearchRequest(
                            sent.subject or "", sent.request_text or "",
                        ).manager_email(),
                    ),
                    recipients=recipients,
                    pdf_message_id=message_id,
                )
            await self._schedule_read(validity, uid)
            if raw is not None:
                await self.session.execute(
                    insert(MailPendingSentCopy)
                    .values(mailbox=self.mailbox, message_id=outgoing_id, message=raw)
                    .on_conflict_do_nothing(),
                )
            await self.session.delete(pending)

    async def recover_sending(self) -> None:
        """Помечает прерванные отправки как результаты с неизвестным статусом."""
        async with self.session.begin():
            ids = (
                await self.session.scalars(
                    update(MailPendingOutgoing)
                    .where(
                        MailPendingOutgoing.mailbox == self.mailbox,
                        MailPendingOutgoing.state == "sending",
                    )
                    .values(state="unknown", next_attempt=func.now() + SENT_CHECK_DELAY)
                    .returning(MailPendingOutgoing.message_id)
                )
            ).all()
            if ids:
                await self.session.execute(
                    update(MailMessage)
                    .where(MailMessage.mailbox == self.mailbox, MailMessage.message_id.in_(ids))
                    .values(
                        status="failed_or_delivery_unknown",
                        processing_error=DELIVERY_UNKNOWN,
                        updated_at=func.now(),
                    )
                )

    async def pending_flags(self, validity: int) -> Sequence[RowMapping]:
        """Исключает старые флаги не-заявок и возвращает ожидающие прочтения UID."""
        async with self.session.begin():
            ignored = select(MailMessage.uid).where(
                MailMessage.mailbox == MailPendingReadFlag.mailbox,
                MailMessage.validity == MailPendingReadFlag.validity,
                MailMessage.uid == MailPendingReadFlag.uid,
                MailMessage.status == "ignored_other",
            ).exists()
            await self.session.execute(
                delete(MailPendingReadFlag).where(
                    MailPendingReadFlag.mailbox == self.mailbox,
                    MailPendingReadFlag.validity == validity,
                    ignored,
                ),
            )
            return (
                (
                    await self.session.execute(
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

    async def delete_flag(self, validity: int, uid: int) -> None:
        """Удаляет отложенный флаг после успешной установки."""
        async with self.session.begin():
            await self.session.execute(
                delete(MailPendingReadFlag).where(
                    MailPendingReadFlag.mailbox == self.mailbox,
                    MailPendingReadFlag.validity == validity,
                    MailPendingReadFlag.uid == uid,
                )
            )

    async def pending_copies(self) -> Sequence[RowMapping]:
        """Возвращает копии отправленных писем, ожидающие архивации."""
        async with self.session.begin():
            return (
                (
                    await self.session.execute(
                        select(MailPendingSentCopy.message_id, MailPendingSentCopy.message)
                        .where(MailPendingSentCopy.mailbox == self.mailbox)
                        .order_by(MailPendingSentCopy.created_at, MailPendingSentCopy.message_id)
                        .limit(20)
                    )
                )
                .mappings()
                .all()
            )

    async def delete_copy(self, message_id: str) -> None:
        """Удаляет отложенную копию после сохранения в папке отправленных."""
        async with self.session.begin():
            await self.session.execute(
                delete(MailPendingSentCopy).where(
                    *self.message_filter(MailPendingSentCopy, message_id)
                )
            )
