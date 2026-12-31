"""Транзакционное состояние почтового процесса в PostgreSQL."""

from datetime import datetime, timedelta

from sqlalchemy import and_, case, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.dml import Update
from sqlalchemy.sql.elements import ColumnElement

from app.domain.calls import WorkHours
from app.domain.followups import FollowupPolicy
from app.infra.models import (
    MailMessage,
    MailPendingOutgoing,
    MailPendingSentCopy,
    TelegramOutbox,
)
from app.mail.messages import ClaimedMail as ClaimedMail
from app.mail.messages import IncomingMail
from app.mail.messages import OutgoingMail as OutgoingMail
from app.mail.notifications import is_service_message
from app.mail.reports import ReportRow, notification

_DEFAULT_HOURS = WorkHours()
_DEFAULT_FOLLOWUPS = FollowupPolicy()
DELIVERY_UNKNOWN = "Отправка не подтверждена. Система проверит папку «Отправленные»."
SENT_CHECK_DELAY = timedelta(minutes=1)
LEGACY_EMPTY_REPLY = "Подходящий автомобиль по текущей выборке объявлений не найден."


def pending_request() -> dict[str, str | ColumnElement[datetime] | ColumnElement[str] | None]:
    """Сбрасывает состояние попытки, оставляя выбор категории вызывающей стороне.

    :returns: Значения столбцов для постановки в обработку.
    """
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


def incoming_fields(message: IncomingMail) -> dict[str, str | list[str] | bool | None]:
    """Сохраняет текст и адресатов для последующей обработки письма.

    :param message: Входящее письмо с заголовками и текстом.
    :returns: Значения для обновления записи письма.
    """
    return {
        "sender": message.sender,
        "subject": message.subject,
        "request_text": message.text,
        "incoming_participants": list(message.participants),
        "incoming_references": message.references,
        "incoming_automated": message.automated,
        "incoming_parse_error": message.parse_error,
    }


def ignored_fields(message: IncomingMail) -> dict[str, str | list[str] | bool | None]:
    """Оставляет обычные письма для проверки, очищает содержимое служебных.

    :param message: Входящее письмо с заголовками и текстом.
    :returns: Значения для обновления записи письма.
    """
    fields = incoming_fields(message)
    if is_service_message(message.sender, message.subject, message.automated):
        fields = dict.fromkeys(fields)
        fields["incoming_automated"] = message.automated
    return fields


def search_end() -> ColumnElement[datetime | None]:
    """Возвращает момент завершения поиска для текущей заявки.

    :returns: Выражение времени окончания поиска.
    """
    return case(
        (
            MailMessage.search_started_at.is_not(None),
            func.coalesce(MailMessage.search_finished_at, func.now()),
        )
    )


def finish_timing() -> dict[str, ColumnElement[datetime | None]]:
    """Возвращает общие поля времени завершения обработки и поиска.

    :returns: Обновления времени завершения обработки.
    """
    return {
        "processing_finished_at": case(
            (MailMessage.processing_started_at.is_not(None), func.now())
        ),
        "search_finished_at": search_end(),
    }


class MailContext:
    """Общая сессия, настройки и условия атомарных обновлений одного ящика.

    :ivar session: Сессия базы данных для текущей операции.
    :ivar mailbox: Почтовый ящик для операции.
    :ivar reports_chat: Чат для отчётов.
    :ivar work_hours: Рабочий календарь.
    :ivar call_reminders_enabled: Включены ли напоминания о звонках.
    :ivar followups: Настройки сопровождения предложений.
    """

    def __init__(
        self,
        session: AsyncSession,
        mailbox: str,
        reports_chat: str = "",
        work_hours: WorkHours = _DEFAULT_HOURS,
        call_reminders_enabled: bool = False,
        followups: FollowupPolicy = _DEFAULT_FOLLOWUPS,
    ) -> None:
        """Принимает сессию БД и нормализованный адрес ящика.

        :param session: Сессия базы данных для текущей операции.
        :param mailbox: Почтовый ящик для операции.
        :param reports_chat: Чат для отчётов.
        :param work_hours: Рабочий календарь.
        :param call_reminders_enabled: Включены ли напоминания о звонках.
        :param followups: Правила повторных обращений.
        :raises ValueError: Не настроен MAIL_ADDRESS.
        """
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
        """Ставит уведомление в очередь в транзакции результата обработки.

        :param row: Строка выборки.
        :param recipients: Адресаты письма.
        :param reason: Причина принятого решения.
        :param sender: Адрес отправителя письма.
        :param pdf_message_id: Идентификатор письма с PDF.
        """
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
        model: type[MailMessage] | type[MailPendingOutgoing] | type[MailPendingSentCopy],
        message_id: str,
    ) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
        """Возвращает условия выборки строки ящика по идентификатору письма.

        :param model: Модель таблицы для проверки состояния письма.
        :param message_id: Идентификатор сообщения.
        :returns: Условия отбора писем.
        """
        return (model.mailbox == self.mailbox, model.message_id == message_id)

    def has_outgoing(self) -> ColumnElement[bool]:
        """Проверяет наличие исходящего письма для строки заявки в текущем ящике.

        :returns: Условие отбора записей в базе.
        """
        return (
            select(MailPendingOutgoing.message_id)
            .where(
                MailPendingOutgoing.mailbox == self.mailbox,
                MailPendingOutgoing.message_id == MailMessage.message_id,
            )
            .exists()
        )

    def unanswered(self) -> ColumnElement[bool]:
        """Разрешает новую обработку, пока нет ответа или попытки его доставки.

        :returns: Условие отбора записей в базе.
        """
        return and_(
            MailMessage.sent_at.is_(None),
            MailMessage.response_text.is_(None),
            MailMessage.response_has_pdf.is_not(True),
            MailMessage.response_pdf.is_(None),
            ~self.has_outgoing(),
        )

    def processing_update(self, claim: ClaimedMail) -> Update:
        """Строит обновление только для действующего захвата письма.

        :param claim: Захваченное письмо с токеном обработки.
        :returns: Запрос изменения состояния обработки.
        """
        return update(MailMessage).where(
            *self.message_filter(MailMessage, claim.message.message_id),
            MailMessage.status == "processing",
            MailMessage.processing_claim == claim.token,
        )
