"""Утренний список звонков по КП без ответа лизинг-менеджера."""

from dataclasses import dataclass
from datetime import datetime
from html import escape

from app.domain.followups import SAMARA


@dataclass(frozen=True)
class CallItem:
    """Содержит только проверенные контакты и реквизиты одной заявки для группы."""

    request_id: str
    uid: int
    vehicle: str
    email: str
    phone: str | None
    reminded: datetime
    link: str | None


@dataclass(frozen=True)
class CallPage:
    """Связывает одну публикацию в Telegram со списком включённых заявок."""

    text: str
    requests: tuple[str, ...]


def call_page(items: list[CallItem], now: datetime) -> CallPage | None:
    """Группирует заявки менеджера и сохраняет каждую строку целиком при переносе страницы."""
    if not items:
        return None
    grouped: dict[str, list[CallItem]] = {}
    for item in items:
        grouped.setdefault(item.email, []).append(item)
    text = (
        f"📞 <b>Кому позвонить · {now.astimezone(SAMARA):%d.%m.%Y}</b>\n"
        "Лизинг-менеджеры не ответили на напоминание по КП."
    )
    requests: list[str] = []
    for email, group in grouped.items():
        numbers = {item.phone for item in group if item.phone}
        phone = f"\n{escape(numbers.pop())}" if len(numbers) == 1 else ""
        contact = f"\n\n<b>{escape(email)}</b>{phone}"
        for item in group:
            title = f"№{item.uid} · {escape(item.vehicle[:120])}"
            if item.link:
                title = f'<a href="{escape(item.link)}">{title}</a>'
            at = item.reminded.astimezone(SAMARA)
            block = f"{contact}\n• {title} · напомнили {at:%d.%m в %H:%M}"
            if requests and len((text + block).encode("utf-16-le")) > 8000:
                return CallPage(text, tuple(requests))
            text += block
            requests.append(item.request_id)
            contact = ""
    return CallPage(text, tuple(requests))
