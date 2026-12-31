"""Сверка ответов в транзакции приёма почты."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import and_, func, or_, select
from sqlalchemy.sql.elements import ColumnElement

from app.domain.followups import OPEN_FEEDBACK_STATES, SAMARA, replacement_requested
from app.domain.mail_thread import EmailSearchRequest
from app.infra.mail.context import MailContext
from app.infra.models import (
    MailFeedback,
    MailMessage,
    TelegramOutbox,
)
from app.mail.notifications import is_service_message
from app.mail.reports import feedback_notification
from app.services.mailbox import IncomingMail


@dataclass(frozen=True)
class MailFeedbackRepository:
    """Сверка ответов в транзакции приёма почты.

    :ivar context: Сессия и настройки обработки почты.
    """

    context: MailContext

    def _feedback_match(
        self,
        message: IncomingMail,
        validity: int,
    ) -> ColumnElement[bool] | None:
        """Сопоставляет точные ссылки, при их отсутствии ищет возможный ответ для проверки.

        :param message: Входящее письмо с заголовками и текстом.
        :param validity: Поколение ящика IMAP (UIDVALIDITY).
        :returns: Условие привязки ответа к заявке, если есть, иначе None.
        """
        f, m = MailFeedback, MailMessage
        references = message.references.split()
        enabled = self.context.followups.enabled(self.context.mailbox)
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

    async def receive_feedback(
        self,
        messages: Sequence[IncomingMail],
        validity: int,
    ) -> set[str]:
        """Связывает ответы с цепочкой КП и ставит уведомления в текущей транзакции.

        :param messages: Сообщения в порядке обработки.
        :param validity: Поколение ящика IMAP (UIDVALIDITY).
        :returns: Уникальные значения из источника.
        """
        handled: set[str] = set()
        f, m = MailFeedback, MailMessage
        for message in messages:
            if message.sender.strip().casefold() == self.context.mailbox:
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
                await self.context.session.execute(
                    select(f, m.sender, m.sent_at, m.subject, m.request_text)
                    .join(m, (m.mailbox == f.mailbox) & (m.message_id == f.request_id))
                    .where(f.mailbox == self.context.mailbox, match)
                    .with_for_update(of=f)
                    .execution_options(populate_existing=True),
                )
            ).all()
            for entry, sender, sent, original_subject, body in entries:
                if message.message_id == entry.request_id:
                    continue
                if self._apply_response(
                    entry,
                    message,
                    references,
                    sender,
                    sent,
                    original_subject,
                    body,
                ):
                    handled.add(message.message_id)
        return handled

    def _apply_response(
        self,
        entry: MailFeedback,
        message: IncomingMail,
        references: list[str],
        sender: str | None,
        sent: datetime | None,
        original_subject: str | None,
        body: str | None,
    ) -> bool:
        """Обновляет цепочку и сообщает, нужно ли исключить письмо из новых заявок.

        :param entry: Запись сопровождения заявки.
        :param message: Входящее письмо с заголовками и текстом.
        :param references: Ссылки на сообщения цепочки.
        :param sender: Адрес отправителя письма.
        :param sent: Сведения об отправке письма.
        :param original_subject: Исходная тема письма.
        :param body: Содержимое сообщения.
        :returns: True, если ответ применён.
        """
        handled = False
        original = EmailSearchRequest(original_subject or "", body or "")
        tracked = entry.first_id is not None or (
            self.context.followups.since is not None
            and sent is not None
            and sent.astimezone(SAMARA).date() >= self.context.followups.since
            and self.context.followups.accepts(
                self.context.mailbox,
                sender or "",
                original_subject or "",
                body or "",
            )
        )
        if tracked:
            recipient = self.context.followups.recipient(sender or "", original)
            if not references:
                if message.sender.casefold() not in ((sender or "").casefold(), recipient):
                    return False
                # Одинаковая тема без заголовков ветки недостаточна для пересылки ответа.
                if not entry.stop_reason:
                    entry.stop_reason = "review"
                    entry.stopped_at = message.received_at or datetime.now(UTC)
                    entry.followup_error = "Возможный ответ без номера ветки"
                    entry.error_at = entry.stopped_at
                return False
            self._record_answer(entry, message, recipient or sender or "", original)
            if (
                entry.first_id in references
                or entry.second_id in references
                or entry.answer_at
                and entry.offer_id in references
            ):
                handled = True
        elif entry.offer_id not in references and entry.followup_id not in references:
            return False
        if not message.delivery_failure:
            return self._update_followup(entry, message, references, original) or handled
        return handled

    def _update_followup(
        self,
        entry: MailFeedback,
        message: IncomingMail,
        references: list[str],
        original: EmailSearchRequest,
    ) -> bool:
        """Регистрирует ответ на напоминание или отменяет ожидающий запрос обратной связи.

        :param entry: Запись сопровождения заявки.
        :param message: Входящее письмо с заголовками и текстом.
        :param references: Ссылки на сообщения цепочки.
        :param original: Заявка на подбор из переписки.
        :returns: True, если состояние сопровождения обновлено.
        """
        handled = False
        if entry.followup_id and entry.followup_id in references:
            handled = True
            if entry.response_id is None:
                entry.response_id = message.message_id
                if self.context.reports_chat:
                    self.context.session.add(
                        TelegramOutbox(
                            mailbox=self.context.mailbox,
                            chat_id=self.context.reports_chat,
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
        """Останавливает касания, отдельно учитывает недоставку и ответы исходного получателя.

        :param entry: Запись сопровождения заявки.
        :param message: Входящее письмо с заголовками и текстом.
        :param sender: Адрес отправителя письма.
        :param original: Заявка на подбор из переписки.
        """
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
        if self.context.reports_chat and not entry.followup_id:
            self.context.session.add(
                TelegramOutbox(
                    mailbox=self.context.mailbox,
                    chat_id=self.context.reports_chat,
                    parts=feedback_notification(message, original.manager_email()),
                    reply_to_request_id=entry.request_id,
                )
            )
