"""Представление почтовых заявок для внутренней группы Telegram."""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from html import escape, unescape

from app.domain.errors import InvalidListing
from app.domain.mail_thread import EmailSearchRequest
from app.domain.urls import validate_public_url
from app.mail.messages import IncomingMail
from app.mail.models import NO_OFFER_STATUS, RESEND_UNCONFIRMED

_STATUS = {
    "sent": "Отправлено",
    "queued": "В очереди",
    "pending_processing": "Ожидает",
    "processing": "В работе",
    NO_OFFER_STATUS: "Нет вариантов",
    "failed_or_delivery_unknown": "Ошибка",
    "delivery_unknown": "Нет подтверждения",
    "cancelled": "Отменено",
}
_MARKETS = {"auto.ru", "www.auto.ru", "auto.drom.ru", "drom.ru", "www.avito.ru", "avito.ru"}


def feedback_notification(message: IncomingMail, manager_email: str | None = None) -> list[str]:
    """Оформляет ответ цитатой Telegram, оставляя реквизиты исходного письма за её пределами.

    :param message: Входящее письмо с заголовками и текстом.
    :param manager_email: Электронная почта менеджера.
    :returns: Части уведомления об ответе.
    """
    header = (
        "Получили обратную связь по обращению.\n\n"
        f"<b>Тема: {escape(message.subject[:100])}</b>\n"
        f"От: {escape(message.sender[:100])}"
    )
    if manager_email:
        header += f"\nЛизинг-менеджер · <b>{_short(manager_email, 254)}</b>"
    body = EmailSearchRequest(message.subject, message.text).customer_reply().text

    parts = [
        f"<blockquote>{escape(body[index : index + 400], quote=False)}</blockquote>"
        for index in range(0, len(body), 400)
    ]
    if not parts:
        return [header]
    parts[0] = f"{header}\n\n{parts[0]}"
    return parts


@dataclass(frozen=True)
class ReportRow:
    """Содержит данные для уведомления без тела письма, PDF и внутренних ошибок.

    :ivar uid: Номер письма в текущем поколении ящика.
    :ivar subject: Тема письма.
    :ivar status: Состояние обработки.
    :ivar vehicle: Обозначение автомобиля.
    :ivar price_rub: Цена предложения в рублях.
    :ivar listing_url: Ссылка на объявление.
    :ivar received_at: Время получения письма сервером.
    :ivar search_providers: Состояния поисковых площадок.
    :ivar search_summary: Сводка результатов подбора.
    :ivar listing_price_rub: Цена объявления в рублях.
    :ivar listing_city: Город из объявления.
    :ivar manager_email: Электронная почта менеджера.
    """

    uid: int
    subject: str | None
    status: str
    vehicle: str | None = None
    price_rub: Decimal | None = None
    listing_url: str | None = None
    received_at: datetime | None = None
    search_providers: dict[str, str] | None = None
    search_summary: str | None = None
    listing_price_rub: Decimal | None = None
    listing_city: str | None = None
    manager_email: str | None = None


def _short(value: str | None, limit: int = 120) -> str:
    """Убирает переносы и экранирует пользовательский текст для Telegram HTML.

    :param value: Исходное значение для проверки.
    :param limit: Максимальное число элементов.
    :returns: Сокращённая строка.
    """
    text = " ".join((value or "").split())
    return escape(text[:limit] + ("…" if len(text) > limit else ""), quote=False)


def _price(value: Decimal | None) -> str:
    """Округляет цену до рублей так же, как в почтовом КП.

    :param value: Исходное значение для проверки.
    :returns: Цена для отображения.
    """
    return f"{value:,.0f} ₽".replace(",", " ") if value is not None else "—"


def _vehicle_link(row: ReportRow) -> str:
    """Встраивает проверенную ссылку объявления в название машины.

    :param row: Строка выборки.
    :returns: Ссылка на автомобиль.
    """
    request = (row.search_summary or "").partition("Поиск по запросу «")[2].partition("»")[0]
    name = _short(row.vehicle or request or row.subject, 70) or "без темы"
    if not row.listing_url:
        return name
    try:
        safe = validate_public_url(row.listing_url, _MARKETS)
    except InvalidListing:
        return name
    return f'<a href="{escape(safe)}">{name}</a>'


def _pages(title: str, lines: Iterable[str], with_pdf: bool) -> list[str]:
    """Умещает подпись документа в 1024 единицы UTF-16, продолжения отправляет текстом.

    :param title: Заголовок для отображения.
    :param lines: Строки текста в порядке вывода.
    :param with_pdf: Прикладывать ли PDF.
    :returns: Страницы сообщения.
    """
    pages: list[str] = []
    current = title
    for line in lines:
        candidate = current + "\n" + line
        if with_pdf and not pages:
            visible = unescape(re.sub(r"<[^>]*>", "", candidate))
            overflow = len(visible.encode("utf-16-le")) > 2048
        else:
            overflow = len(candidate.encode("utf-16-le")) > 8000
        if overflow and current != title:
            pages.append(current)
            current = title.split("\n")[0] + " · продолжение"
        current += "\n" + line
    return [*pages, current]


def notification(
    row: ReportRow,
    *,
    recipients: tuple[str, ...] = (),
    reason: str | None = None,
    sender: str | None = None,
    with_pdf: bool = False,
) -> list[str]:
    """Различает подтверждённую отправку, пустую выдачу и сбой обработки.

    :param row: Строка выборки.
    :param recipients: Адресаты письма.
    :param reason: Причина принятого решения.
    :param sender: Адрес отправителя письма.
    :param with_pdf: Прикладывать ли PDF.
    :returns: Части уведомления.
    """
    success = row.status == "sent"
    if success:
        label = "КП создано и отправлено"
    elif row.status == NO_OFFER_STATUS:
        label = "КП не подготовлено · нужен ручной поиск"
    elif row.status == "delivery_unknown":
        label = "КП создано"
        if reason == RESEND_UNCONFIRMED:
            reason = None
    else:
        label = "Ошибка обработки заявки"
    lines = ["", f"<b>Обращение</b>\n{_short(row.subject) or 'Без темы'}"]
    if sender:
        lines.append(f"От кого · {_short(sender, 254)}")
    if row.manager_email:
        lines.append(f"Лизинг-менеджер · <b>{_short(row.manager_email, 254)}</b>")
    if row.vehicle or row.price_rub is not None or row.listing_url:
        lines.extend(
            [
                "",
                "<b>Предложение</b>",
                f"🚗 <b>{_vehicle_link(row)}</b> · {_short(row.listing_city) or '—'}",
                f"Цена в объявлении · {_price(row.listing_price_rub)}",
                f"Цена в КП · <b>{_price(row.price_rub)}</b>",
            ],
        )
    if row.search_summary and not success:
        summary = re.split(r"\s*•\s*", row.search_summary.strip())
        lines.extend(["", "<b>Параметры поиска</b>", _short(summary[0], 200)])
        lines.extend(f"• {_short(item, 200)}" for item in summary[1:] if item.strip())
    if reason:
        lines.extend(["", f"<b>Результат</b>\n{_short(reason, 550)}"])
    failed = [name for name, state in (row.search_providers or {}).items() if state == "failed"]
    if failed:
        lines.append("Сбой поиска · " + _short(", ".join(failed)))
    return _pages(f"<b>{label}</b>", lines, with_pdf)


def _report_row(row: ReportRow) -> str:
    """Показывает статус каждой заявки и отличает сбой поиска от неподтверждённой отправки.

    :param row: Строка выборки.
    :returns: Строка отчёта.
    """
    city = _short(row.listing_city, 60) or "—"
    status = row.status
    if status == "failed_or_delivery_unknown" and (row.vehicle or row.price_rub is not None):
        status = "delivery_unknown"
    return (
        f"<tr><td>{_vehicle_link(row)}</td><td>{city}</td>"
        f"<td>{_price(row.listing_price_rub)}</td>"
        f"<td><b>{_price(row.price_rub)}</b></td>"
        f"<td>{_STATUS.get(status, 'Неизвестно')}</td></tr>"
    )


def _report_pages(title: str, rows: list[ReportRow]) -> list[str]:
    """Сохраняет порядок заявок и повторяет заголовки таблицы на каждой странице.

    :param title: Заголовок для отображения.
    :param rows: Строки выборки.
    :returns: Страницы отчёта.
    """
    sent = sum(row.status == "sent" for row in rows)
    page = f"<h2>{title}</h2><p>Заявок <b>{len(rows)}</b> · Отправлено КП <b>{sent}</b></p>"
    if not rows:
        return [page]
    table = (
        "<table bordered compact><tr>"
        "<th>Авто</th><th>Город</th><th>Цена</th><th>Цена в КП</th><th>Статус</th></tr>"
    )
    pages = []
    page += table
    for index, row in enumerate(rows):
        entry = _report_row(row)
        if index and len((page + entry + "</table>").encode("utf-16-le")) > 8000:
            pages.append(page + "</table>")
            page = f"<h2>{title} · продолжение</h2>" + table
        page += entry
    return [*pages, page + "</table>"]


def daily_report(rows: list[ReportRow], now: datetime) -> list[str]:
    """Исключает отменённые заявки из итогов за сегодня и после вчерашней сводки.

    :param rows: Строки выборки.
    :param now: Момент, относительно которого выполняется проверка.
    :returns: Части суточного отчёта.
    """
    previous: list[ReportRow] = []
    today: list[ReportRow] = []
    for row in rows:
        if row.status == "cancelled":
            continue
        assert row.received_at is not None
        received = row.received_at.astimezone(now.tzinfo)
        target = today if received.date() == now.date() else previous
        target.append(row)
    pages = _report_pages(f"КП за {now:%d.%m.%Y}", today)
    if previous:
        pages.extend(_report_pages("Вчера после сводки", previous))
    return pages
