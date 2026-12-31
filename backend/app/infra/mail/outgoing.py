"""Очередь исходящих писем и подтверждение доставки."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.sql.elements import ColumnElement

from app.domain.errors import StateConflict
from app.domain.mail_thread import EmailSearchRequest
from app.infra.mail.context import (
    DELIVERY_UNKNOWN,
    LEGACY_EMPTY_REPLY,
    SENT_CHECK_DELAY,
    MailContext,
    OutgoingMail,
)
from app.infra.models import (
    MailCursor,
    MailFeedback,
    MailMessage,
    MailPendingOutgoing,
    MailPendingReadFlag,
    MailPendingSentCopy,
)
from app.mail.messages import DueMail
from app.mail.models import NO_OFFER_STATUS
from app.mail.reports import ReportRow


@dataclass(frozen=True)
class MailOutgoingRepository:
    """Очередь исходящих писем и подтверждение доставки.

    :ivar context: Сессия и настройки обработки почты.
    """

    context: MailContext

    async def _schedule_read(self, validity: int, uid: int) -> None:
        """Ставит отметку прочтения в очередь текущей транзакции.

        :param validity: Поколение ящика IMAP (UIDVALIDITY).
        :param uid: Номер письма в текущем поколении ящика.
        """
        await self.context.session.execute(
            insert(MailPendingReadFlag)
            .values(mailbox=self.context.mailbox, validity=validity, uid=uid)
            .on_conflict_do_nothing()
        )

    def _outgoing_due(self) -> ColumnElement[bool]:
        """Разрешает сверку только для сохранённых КП текущего поколения без отметки отправки.

        :returns: Условие отбора записей в базе.
        """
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
            p.mailbox == self.context.mailbox,
            p.next_attempt <= func.now(),
            p.manual_review.is_(False),
            or_(p.state == "queued", and_(p.state == "unknown", eligible)),
        )

    async def due_outgoing(self) -> Sequence[DueMail]:
        """Возвращает готовые к отправке или сверке письма в порядке очереди.

        :returns: Письма с наступившим сроком отправки.
        """
        async with self.context.session.begin():
            ids = await self.context.session.scalars(
                select(MailPendingOutgoing.message_id)
                .where(self._outgoing_due())
                .order_by(
                    MailPendingOutgoing.next_attempt,
                    MailPendingOutgoing.created_at,
                    MailPendingOutgoing.message_id,
                )
                .limit(20),
            )
            return [DueMail(message_id=message_id) for message_id in ids]

    async def claim_outgoing(self, message_id: str) -> OutgoingMail | None:
        """Захватывает письмо для SMTP или проверки, не удерживая блокировку на время сети.

        :param message_id: Идентификатор сообщения.
        :returns: Захваченное письмо для отправки, если есть, иначе None.
        """
        async with self.context.session.begin():
            row = await self.context.session.scalar(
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
        """Фиксирует единственный повтор до вызова SMTP, в том числе на случай перезапуска.

        :param message_id: Идентификатор сообщения.
        :returns: True, если повторная отправка зарезервирована.
        """
        async with self.context.session.begin():
            reserved = await self.context.session.scalar(
                update(MailPendingOutgoing)
                .where(
                    *self.context.message_filter(MailPendingOutgoing, message_id),
                    MailPendingOutgoing.state == "sending",
                    MailPendingOutgoing.resend_attempted.is_(False),
                )
                .values(resend_attempted=True)
                .returning(MailPendingOutgoing.message_id),
            )
            return reserved is not None

    async def _cancel_legacy_empty_reply(self, message_id: str) -> bool:
        """Переносит ещё не отправленный ответ без КП в историю для проверки.

        :param message_id: Идентификатор сообщения.
        :returns: True, если устаревший ответ отменён.
        """
        cancelled = await self.context.session.scalar(
            update(MailMessage)
            .where(
                *self.context.message_filter(MailMessage, message_id),
                MailMessage.status == "queued",
                MailMessage.category == "request",
                MailMessage.response_has_pdf.is_(False),
                MailMessage.response_text.startswith(LEGACY_EMPTY_REPLY, autoescape=True),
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
        await self.context.session.execute(
            delete(MailPendingOutgoing).where(
                *self.context.message_filter(MailPendingOutgoing, message_id),
                MailPendingOutgoing.state == "sending",
            )
        )
        return True

    async def retry_outgoing(self, entry: OutgoingMail, delay: int) -> None:
        """Откладывает отправку на delay секунд, сохраняя требование сверки после обрыва.

        :param entry: Захваченный ответ для отправки.
        :param delay: Задержка до повтора в секундах.
        """
        async with self.context.session.begin():
            await self.context.session.execute(
                update(MailPendingOutgoing)
                .where(
                    *self.context.message_filter(MailPendingOutgoing, entry.message_id),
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
        """Откладывает сверку на время индексации IMAP либо останавливает автоповтор.

        :param message_id: Идентификатор сообщения.
        :param manual_reason: Причина передачи оператору.
        :raises StateConflict: Состояние отправки изменилось при проверке доставки.
        """
        async with self.context.session.begin():
            changed = await self.context.session.scalar(
                update(MailPendingOutgoing)
                .where(
                    *self.context.message_filter(MailPendingOutgoing, message_id),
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
            result = await self.context.session.execute(
                update(MailMessage)
                .where(*self.context.message_filter(MailMessage, message_id))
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
                self.context._notify(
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
                            row.subject or "",
                            row.request_text or "",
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
        """Фиксирует отправку и прочтение, пропуская архивацию найденного в IMAP ответа.

        :param message_id: Идентификатор сообщения.
        :param uid: Номер письма в текущем поколении ящика.
        :param validity: Поколение ящика IMAP (UIDVALIDITY).
        :param outgoing_id: Идентификатор исходящего письма.
        :param raw: Данные до разбора.
        :param recipients: Адресаты письма.
        :raises RuntimeError: Состояние отправки изменилось; требуется ручная проверка.
        """
        async with self.context.session.begin():
            pending = await self.context.session.scalar(
                select(MailPendingOutgoing)
                .where(
                    *self.context.message_filter(MailPendingOutgoing, message_id),
                    MailPendingOutgoing.state == "sending",
                )
                .with_for_update()
            )
            if not pending:
                raise RuntimeError("Состояние отправки изменилось; требуется ручная проверка")
            result = await self.context.session.execute(
                update(MailMessage)
                .where(*self.context.message_filter(MailMessage, message_id))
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
                schedule_call = (
                    self.context.call_reminders_enabled
                    and not self.context.followups.enabled(self.context.mailbox)
                )
                await self.context.session.execute(
                    insert(MailFeedback)
                    .values(
                        mailbox=self.context.mailbox,
                        request_id=message_id,
                        offer_id=outgoing_id,
                        due_at=self.context.work_hours.due(now) if schedule_call else now,
                        state="call_pending" if schedule_call else "claim_only",
                        call_chat=self.context.reports_chat or None,
                    )
                    .on_conflict_do_nothing(),
                )
                self.context._notify(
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
                            sent.subject or "",
                            sent.request_text or "",
                        ).manager_email(),
                    ),
                    recipients=recipients,
                    pdf_message_id=message_id,
                )
            await self._schedule_read(validity, uid)
            if raw is not None:
                await self.context.session.execute(
                    insert(MailPendingSentCopy)
                    .values(mailbox=self.context.mailbox, message_id=outgoing_id, message=raw)
                    .on_conflict_do_nothing(),
                )
            await self.context.session.delete(pending)
