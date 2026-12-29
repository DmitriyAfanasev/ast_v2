"""Ежедневные события сопровождения в существующем чате мониторинга."""

from collections import Counter
from datetime import datetime, time
from html import escape

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from app.domain.followups import OPEN_FEEDBACK_STATES, SAMARA, FollowupPolicy
from app.infra.models import MailFeedback, MailMessage

LABELS = (
    "КП отправлено",
    "Напоминание 1",
    "Напоминание 2",
    "Ответы",
    "Запросы замены",
    "Открытые без решения",
    "Ошибки",
)


def _pages(events: list[tuple[datetime, str, str, str]], now: datetime) -> list[str]:
    """Делит строки между страницами Telegram, не публикуя адреса и тексты."""
    counts = Counter(label for _, _, label, _ in events)
    title = f"<h2>Сопровождение КП · {now.astimezone(SAMARA):%d.%m.%Y} · Самара</h2>"
    page = title + "<p>" + " · ".join(f"{key} <b>{counts[key]}</b>" for key in LABELS) + "</p>"
    pages = []
    for when, uid, label, detail in sorted(events):
        line = f"<p>{when.astimezone(SAMARA):%d.%m %H:%M} · #{uid} · {label}{escape(detail)}</p>"
        if len((page + line).encode("utf-16-le")) > 8000:
            pages.append(page)
            page = title
        page += line
    return [*pages, page]


async def followup_report(
    session: AsyncSession,
    mailbox: str,
    policy: FollowupPolicy,
    start: datetime,
    now: datetime,
) -> list[str]:
    """Отбирает события по времени действия и все открытые КП независимо от даты заявки."""
    if not policy.since or not policy.enabled(mailbox):
        return []
    f, m = MailFeedback, MailMessage
    records = await session.execute(
        select(f, m.uid, m.validity, m.sent_at, m.sender, m.subject, m.request_text, m.status)
        .options(defer(f.message))
        .join(m, (m.mailbox == f.mailbox) & (m.message_id == f.request_id))
        .where(
            f.mailbox == mailbox,
            m.category == "request",
            m.response_has_pdf.is_(True),
            m.sent_at >= datetime.combine(policy.since, time.min, SAMARA),
            m.sent_at < now,
        ),
    )
    events: list[tuple[datetime, str, str, str]] = []
    failed = await session.execute(
        select(m.uid, m.validity, m.updated_at, m.sender, m.subject, m.request_text).where(
            m.mailbox == mailbox,
            m.status == "failed_or_delivery_unknown",
            m.response_has_pdf.is_(True),
            m.updated_at >= max(start, datetime.combine(policy.since, time.min, SAMARA)),
            m.updated_at < now,
        ),
    )
    for row in failed:
        if policy.accepts(mailbox, row.sender or "", row.subject or "", row.request_text or ""):
            events.append(
                (
                    row.updated_at,
                    f"{row.validity}/{row.uid}",
                    LABELS[6],
                    " · КП не подтверждено",
                )
            )
    for feedback, uid, validity, sent, sender, subject, body, status in records:
        if not sent or not policy.accepts(mailbox, sender or "", subject or "", body or ""):
            continue
        key = f"{validity}/{uid}"
        for label, when in zip(
            LABELS[:5],
            (
                sent,
                feedback.first_at,
                feedback.second_at,
                feedback.answer_at,
                feedback.replacement_at,
            ),
            strict=True,
        ):
            if when and start <= when < now:
                events.append((when, key, label, ""))
        if (
            status == "sent"
            and feedback.state in OPEN_FEEDBACK_STATES
            and not feedback.response_id
            and feedback.stop_reason in (None, "review", "mismatch")
        ):
            events.append((sent, key, LABELS[5], " · с отправки КП"))
        if feedback.error_at and start <= feedback.error_at < now:
            events.append((feedback.error_at, key, LABELS[6], f" · {feedback.followup_error}"))
        if feedback.stopped_at and start <= feedback.stopped_at < now:
            reason = {
                "bounce": "недоставка",
                "foreign": "другой отправитель",
                "mismatch": "нужно исправить КП",
            }.get(feedback.stop_reason or "")
            if reason:
                events.append((feedback.stopped_at, key, LABELS[6], f" · {reason}"))
    return _pages(events, now)
