"""Утренний список звонков по КП без ответа лизинг-менеджера."""

from dataclasses import dataclass
from datetime import datetime
from html import escape

from app.domain.followups import SAMARA


@dataclass(frozen=True)
class CallItem:
    """Содержит только проверенные контакты и реквизиты одной заявки для группы.

    :ivar request_id: Идентификатор запроса.
    :ivar uid: Номер письма в текущем поколении ящика.
    :ivar vehicle: Обозначение автомобиля.
    :ivar email: Адрес электронной почты.
    :ivar phone: Контактный номер телефона.
    :ivar reminded: Признак отправки напоминания.
    :ivar link: Ссылка на ресурс.
    """

    request_id: str
    uid: int
    vehicle: str
    email: str
    phone: str | None
    reminded: datetime
    link: str | None


@dataclass(frozen=True)
class CallPage:
    """Связывает одну публикацию в Telegram со списком включённых заявок.

    :ivar text: Обрабатываемый текст.
    :ivar requests: Заявки по отдельным автомобилям.
    """

    text: str
    requests: tuple[str, ...]


def _contact(email: str, items: list[CallItem]) -> str:
    """Выделяет единственный номер менеджера, при неоднозначности оставляет почту.

    :param email: Адрес электронной почты.
    :param items: Элементы выборки.
    :returns: Контактная строка.
    """
    numbers = {item.phone for item in items if item.phone}
    if len(numbers) == 1:
        return f"📱 <b>{escape(numbers.pop())}</b>\n✉️ {escape(email)}"
    return f"✉️ <b>{escape(email)}</b>"


def _offer(item: CallItem) -> str:
    """Разносит ссылку на КП и время напоминания по двум строкам.

    :param item: Элемент текущей выборки.
    :returns: Описание предложения.
    """
    title = f"№{item.uid} · {escape(item.vehicle[:120])}"
    if item.link:
        title = f'<a href="{escape(item.link)}">{title}</a>'
    reminded = item.reminded.astimezone(SAMARA)
    return f"{title}\n<i>Напомнили {reminded:%d.%m в %H:%M}</i>"


def call_page(items: list[CallItem], now: datetime) -> CallPage | None:
    """Собирает страницу с отдельным блоком на менеджера и счётчиками видимых заявок.

    :param items: Элементы выборки.
    :param now: Момент, относительно которого выполняется проверка.
    :returns: Страница напоминаний о звонках, если есть, иначе None.
    """
    if not items:
        return None
    grouped: dict[str, list[CallItem]] = {}
    for item in items:
        grouped.setdefault(item.email, []).append(item)
    title = f"📞 <b>Кому позвонить · {now.astimezone(SAMARA):%d.%m.%Y}</b>"
    blocks: list[str] = []
    requests: list[str] = []
    # Оставляем запас для заголовка и счётчиков. Цитата не переходит на другую страницу.
    remaining = 7600
    for email, group in grouped.items():
        contact = _contact(email, group)
        offers: list[str] = []
        remaining -= len(f"\n\n{contact}\n<blockquote></blockquote>".encode("utf-16-le"))
        for item in group:
            offer = _offer(item)
            remaining -= len(("\n\n" + offer).encode("utf-16-le"))
            if requests and remaining < 0:
                break
            offers.append(offer)
            requests.append(item.request_id)
        if offers:
            body = "\n\n".join(offers)
            blocks.append(f"{contact}\n<blockquote>{body}</blockquote>")
        if remaining < 0:
            break
    counts = f"КП без ответа — <b>{len(requests)}</b> · Менеджеров — <b>{len(blocks)}</b>"
    return CallPage(f"{title}\n{counts}\n\n" + "\n\n".join(blocks), tuple(requests))
