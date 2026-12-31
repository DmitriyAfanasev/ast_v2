"""Проекция сопровождения для фильтра, карточки и счётчиков почтовой истории."""

from datetime import datetime, time

from sqlalchemy import and_, case, false, func, or_, select
from sqlalchemy.engine import RowMapping
from sqlalchemy.sql import ColumnElement, Subquery

from app.domain.calls import WorkHours
from app.domain.followups import (
    OPEN_FEEDBACK_STATES,
    RECIPIENT,
    SAMARA,
    SERVICE_MAIL,
    TEST_MAIL,
    FollowupIssue,
    FollowupPolicy,
    reminder_due,
)
from app.domain.mail_thread import EmailSearchRequest
from app.infra.mail_followups import PostgresFollowups
from app.infra.models import MailCursor, MailFeedback, MailMessage
from app.mail.models import FollowupFilter, FollowupHistory, FollowupStatus


def _scheduled(mailbox: str, policy: FollowupPolicy) -> ColumnElement[bool]:
    """Отсекает заявки вне текущей очереди до пагинации, не проверяя почту по сети.

    :param mailbox: Почтовый ящик для операции.
    :param policy: Правила повторных обращений.
    :returns: Условие отбора записей в базе.
    """
    if not policy.since or not policy.enabled(mailbox):
        return false()
    m, f = MailMessage, MailFeedback
    sender = func.lower(m.sender)
    target = (
        sender == policy.control
        if policy.control
        else ~func.concat_ws(" ", sender, m.subject, m.request_text).regexp_match(
            TEST_MAIL.pattern,
            flags="i",
        )
    )
    generation = select(MailCursor.validity).where(MailCursor.mailbox == mailbox)
    return and_(
        m.sent_at >= datetime.combine(policy.since, time.min, SAMARA),
        m.validity == generation.scalar_subquery(),
        f.state.in_(OPEN_FEEDBACK_STATES),
        f.state != "listed",
        f.stop_reason.is_(None),
        f.response_id.is_(None),
        f.second_id.is_(None),
        sender != mailbox,
        sender.regexp_match(RECIPIENT.pattern),
        ~sender.regexp_match(SERVICE_MAIL.pattern),
        target,
        ~PostgresFollowups.duplicate_offer(),
    )


def followup_rows(mailbox: str, policy: FollowupPolicy) -> Subquery:
    """Сохраняет фактические события при отключении отправки, планирует только активные.

    :param mailbox: Почтовый ящик для операции.
    :param policy: Правила повторных обращений.
    :returns: Подзапрос состояния сопровождения.
    """
    m, f, status = MailMessage, MailFeedback, FollowupStatus
    planned = _scheduled(mailbox, policy)
    stage = case(
        (f.replacement_at.is_not(None), status.REPLACEMENT.value),
        (f.answer_at.is_not(None), status.ANSWERED.value),
        (
            or_(f.stop_reason == "mismatch", f.followup_error == FollowupIssue.MISMATCH.value),
            status.CORRECTION.value,
        ),
        (f.stop_reason.in_(("review", "foreign", "bounce")), status.ERROR.value),
        (f.stop_reason.is_not(None), status.STOPPED.value),
        (f.followup_error.is_not(None), status.ERROR.value),
        (f.second_at.is_not(None), status.SECOND.value),
        (f.second_id.is_not(None), status.ERROR.value),
        (f.first_at.is_not(None), status.FIRST.value),
        (f.first_id.is_not(None), status.ERROR.value),
        (planned, status.WAITING.value),
    )
    return (
        select(
            f.request_id,
            f.response_id,
            f.first_at,
            f.second_at,
            f.answer_at,
            f.replacement_at,
            f.stopped_at,
            f.stop_reason,
            f.followup_error,
            f.error_at,
            f.pause,
            planned.label("planned"),
            stage.label("followup_status"),
        )
        .join(m, (m.mailbox == f.mailbox) & (m.message_id == f.request_id))
        .where(
            f.mailbox == mailbox,
            f.followup_id.is_(None),
            m.status == "sent",
            m.category == "request",
            m.response_has_pdf.is_(True),
            m.sent_at.is_not(None),
        )
        .subquery()
    )


def matches_followup(rows: Subquery, value: FollowupFilter) -> ColumnElement[bool]:
    """Включает запросы замены в ответы, а обе стадии без реакции в фильтр ожидания.

    :param rows: Строки выборки.
    :param value: Исходное значение для проверки.
    :returns: Условие отбора записей в базе.
    """
    stage = rows.c.followup_status
    match: ColumnElement[bool]
    if value == "all":
        match = stage.is_not(None)
    elif value == "unanswered":
        match = stage.in_(("first", "second"))
    elif value == FollowupStatus.ANSWERED:
        match = stage.in_(("answered", "replacement"))
    else:
        match = stage == value
    return MailMessage.message_id.in_(select(rows.c.request_id).where(match))


def followup_details(row: RowMapping, hours: WorkHours) -> FollowupHistory | None:
    """Извлекает только ответ адресата и рассчитывает срок по календарю воркера.

    :param row: Строка выборки.
    :param hours: Рабочий календарь.
    :returns: История сопровождения, если есть, иначе None.
    """
    if not row["followup_status"]:
        return None
    status = FollowupStatus(row["followup_status"])
    answer = None
    if row["answer_at"] and row.get("answer_body"):
        original = EmailSearchRequest(row["subject"] or "", row["request_text"] or "")
        author = (row["answer_sender"] or "").casefold()
        if author and author in ((row["sender"] or "").casefold(), original.manager_email()):
            answer = EmailSearchRequest(
                row["answer_subject"] or "", row["answer_body"],
            ).customer_reply().text
    next_at = None
    if row["planned"] and status in (FollowupStatus.WAITING, FollowupStatus.FIRST):
        next_at = reminder_due(row["sent_at"], row["first_at"], row["pause"], hours)
    return FollowupHistory(
        status=status,
        first_at=row["first_at"],
        second_at=row["second_at"],
        answer_at=row["answer_at"],
        replacement_at=row["replacement_at"],
        answer=answer,
        next_at=next_at,
        stopped_at=row["stopped_at"],
        stop_reason=row["stop_reason"],
        error=row["followup_error"],
        error_at=row["error_at"],
    )
