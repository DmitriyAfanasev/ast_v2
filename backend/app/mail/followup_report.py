"""Ежедневные события сопровождения в существующем чате мониторинга."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, time
from html import escape

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from app.domain.followups import OPEN_FEEDBACK_STATES, SAMARA, FollowupPolicy
from app.infra.models import MailFeedback, MailMessage
from app.infra.telegram import telegram_target
from app.mail.search_parameters import saved_searches


@dataclass(frozen=True)
class ReportEvent:
    """Одно событие сводки с фактическим временем и безопасным пояснением.

    :ivar at: Момент события.
    :ivar label: Подпись для отображения.
    :ivar detail: Пояснение к результату.
    """

    at: datetime
    label: str
    detail: str = ""


@dataclass(frozen=True)
class OfferEvents:
    """Группирует события одного КП и хранит привязку к исходному уведомлению.

    :ivar key: Ключ записи.
    :ivar vehicle: Обозначение автомобиля.
    :ivar link: Ссылка на ресурс.
    :ivar events: События в порядке обработки.
    """

    key: str
    vehicle: str
    link: str | None
    events: list[ReportEvent]


_SECTIONS = {
    "Ошибка": "🔴 Ошибки",
    "Запрошена замена": "🟠 Запрошена замена",
    "Открыта без решения": "🟡 Без решения",
    "Получен ответ": "🟢 Ответы без запроса замены",
    "Напоминание отправлено": "🔵 Отправлено напоминание",
    "КП отправлено": "⚪ КП отправлено",
}


def _status(group: OfferEvents) -> str:
    """Выбирает один раздел по последнему результату, сохраняя события в истории заявки.

    :param group: Группа для обработки.
    :returns: Подпись состояния.
    """
    outcomes = {"Ошибка", "Запрошена замена", "Получен ответ"}
    result = max(
        (event for event in group.events if event.label in outcomes),
        key=lambda event: (event.at, event.label == "Запрошена замена"),
        default=None,
    )
    if result:
        return result.label
    labels = {event.label for event in group.events}
    return next(label for label in _SECTIONS if label in labels)


def _vehicle(summary: str | None, offer: str | None) -> str:
    """Показывает запрошенные модели и предложенную версию без темы и текста письма.

    :param summary: Краткое описание результата.
    :param offer: Подготовленное коммерческое предложение.
    :returns: Название автомобиля.
    """
    requested = ", ".join(dict.fromkeys(item["vehicle"] for item in saved_searches(summary)))
    vehicle = " ".join((offer or "").split())
    if requested and vehicle and not vehicle.lower().replace("-", "").startswith(
        requested.lower().replace("-", ""),
    ):
        vehicle = f"{requested} → {vehicle}"
    title = vehicle or requested or "Модель не указана"
    return title[:119] + "…" if len(title) > 120 else title


def _block(group: OfferEvents) -> str:
    """Оставляет номер заявки и ссылку на сообщение с КП рядом с автомобилем.

    :param group: Группа для обработки.
    :returns: Блок уведомления.
    """
    link = f' · <a href="{escape(group.link)}">Открыть КП</a>' if group.link else ""
    lines = [f"<p><b>{escape(group.vehicle)}</b></p>", f"<p>Заявка #{group.key}{link}</p>"]
    paired = {
        "Открыта без решения": "КП отправлено",
        "Запрошена замена": "Получен ответ",
    }
    labels = {(event.at, event.label) for event in group.events}
    for event in sorted(group.events, key=lambda item: item.at):
        if (event.at, paired.get(event.label)) in labels:
            continue
        stamp = event.at.astimezone(SAMARA).strftime("%d.%m %H:%M")
        if event.label == "Открыта без решения":
            lines.append(f"<p>Открыта с {stamp}</p>")
            continue
        detail = f" · {escape(event.detail[:140])}" if event.detail else ""
        if event.label == "Получен ответ" and (event.at, "Запрошена замена") in labels:
            detail = " · запрошена замена"
        lines.append(f"<p>{stamp} · {event.label}{detail}</p>")
    return "".join(lines)


def _pages(groups: list[OfferEvents], now: datetime) -> list[str]:
    """Считает события отдельно от заявок и повторяет заголовок раздела при переносе.

    :param groups: Группы результатов.
    :param now: Момент, относительно которого выполняется проверка.
    :returns: Страницы сообщения.
    """
    counts = Counter(event.label for group in groups for event in group.events)
    title = f"<h2>Сопровождение КП · {now.astimezone(SAMARA):%d.%m.%Y} · Самара</h2>"
    page = (
        title
        + f'<p>КП отправлено — <b>{counts["КП отправлено"]}</b> · '
        f'Напоминания — <b>{counts["Напоминание отправлено"]}</b></p>'
        f'<p>Ответы — <b>{counts["Получен ответ"]}</b> · '
        f'Запросы замены — <b>{counts["Запрошена замена"]}</b></p>'
        f'<p>Открыто без решения — <b>{counts["Открыта без решения"]}</b> · '
        f'Ошибки — <b>{counts["Ошибка"]}</b></p>'
    )
    sections: dict[str, list[OfferEvents]] = defaultdict(list)
    for group in sorted(groups, key=lambda g: max(e.at for e in g.events), reverse=True):
        sections[_status(group)].append(group)
    pages = []
    for status, label in _SECTIONS.items():
        section = sections.get(status, [])
        heading = f"<h3>{label} · {len(section)}</h3>"
        for index, group in enumerate(section):
            block = _block(group)
            prefix = "" if index else heading
            if len((page + prefix + block).encode("utf-16-le")) > 8000:
                pages.append(page)
                page = title
                prefix = heading
            page += prefix + block
    return [*pages, page]


def _events(
    feedback: MailFeedback,
    sent: datetime,
    status: str,
    start: datetime,
    now: datetime,
) -> list[ReportEvent]:
    """Считает события за период и добавляет открытые КП независимо от даты отправки.

    :param feedback: Запись сопровождения заявки.
    :param sent: Время отправки письма.
    :param status: Состояние обработки.
    :param start: Начальная граница.
    :param now: Момент, относительно которого выполняется проверка.
    :returns: События отчёта.
    """
    events = [
        ReportEvent(at, label)
        for at, label in (
            (sent, "КП отправлено"),
            (feedback.first_at, "Напоминание отправлено"),
            (feedback.second_at, "Напоминание отправлено"),
            (feedback.answer_at, "Получен ответ"),
            (feedback.replacement_at, "Запрошена замена"),
        )
        if at and start <= at < now
    ]
    if (
        status == "sent"
        and feedback.state in OPEN_FEEDBACK_STATES
        and not feedback.response_id
        and feedback.stop_reason in (None, "review", "mismatch")
    ):
        events.append(ReportEvent(sent, "Открыта без решения"))
    if feedback.error_at and start <= feedback.error_at < now:
        events.append(ReportEvent(feedback.error_at, "Ошибка", feedback.followup_error or ""))
    if feedback.stopped_at and start <= feedback.stopped_at < now:
        reason = {
            "bounce": "недоставка",
            "foreign": "другой отправитель",
            "mismatch": "нужно исправить КП",
        }.get(feedback.stop_reason or "")
        if reason:
            events.append(ReportEvent(feedback.stopped_at, "Ошибка", reason))
    return events


async def followup_report(
    session: AsyncSession,
    mailbox: str,
    policy: FollowupPolicy,
    start: datetime,
    now: datetime,
    *,
    chat: str = "",
) -> list[str]:
    """Привязывает каждую группу к КП только в том чате, куда доставили уведомление.

    :param session: Сессия базы данных для текущей операции.
    :param mailbox: Почтовый ящик для операции.
    :param policy: Правила повторных обращений.
    :param start: Начальная граница.
    :param now: Момент, относительно которого выполняется проверка.
    :param chat: Адрес чата уведомлений.
    :returns: Части отчёта о сопровождении.
    """
    if not policy.since or not policy.enabled(mailbox):
        return []
    f, m = MailFeedback, MailMessage
    since = datetime.combine(policy.since, time.min, SAMARA)
    columns = (
        m.uid, m.validity, m.sender, m.subject, m.request_text, m.offer_vehicle, m.search_summary,
    )
    records = await session.execute(
        select(f, *columns, m.sent_at, m.status)
        .options(defer(f.message))
        .join(m, (m.mailbox == f.mailbox) & (m.message_id == f.request_id))
        .where(
            f.mailbox == mailbox,
            m.category == "request",
            m.response_has_pdf.is_(True),
            m.sent_at >= since,
            m.sent_at < now,
        ),
    )
    groups: list[OfferEvents] = []
    failed = await session.execute(
        select(*columns, m.updated_at).where(
            m.mailbox == mailbox,
            m.status == "failed_or_delivery_unknown",
            m.response_has_pdf.is_(True),
            m.updated_at >= max(start, since),
            m.updated_at < now,
        ),
    )
    for failure in failed:
        if policy.accepts(
            mailbox, failure.sender or "", failure.subject or "", failure.request_text or "",
        ):
            groups.append(
                OfferEvents(
                    f"{failure.validity}/{failure.uid}",
                    _vehicle(failure.search_summary, failure.offer_vehicle),
                    None,
                    [ReportEvent(failure.updated_at, "Ошибка", "КП не подтверждено")],
                ),
            )
    for row in records:
        if not policy.accepts(mailbox, row.sender or "", row.subject or "", row.request_text or ""):
            continue
        feedback = row[0]
        events = _events(feedback, row.sent_at, row.status, start, now)
        if not events:
            continue
        link = None
        if chat and feedback.call_chat == chat and feedback.telegram_message_id:
            link = telegram_target(chat).message_link(feedback.telegram_message_id)
        groups.append(
            OfferEvents(
                f"{row.validity}/{row.uid}",
                _vehicle(row.search_summary, row.offer_vehicle),
                link,
                events,
            ),
        )
    return _pages(groups, now)
