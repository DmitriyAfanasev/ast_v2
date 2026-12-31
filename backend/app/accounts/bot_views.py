"""Общие экраны личного кабинета Telegram и MAX."""

import re
from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID
from zoneinfo import ZoneInfo

from app.accounts.models import AccountProfile
from app.quotes.models import Quote, Status
from app.quotes.quota import QUOTE_QUOTA_TIMEZONE


@dataclass(frozen=True)
class Button:
    """Подписывает действие, которое проверяется повторно при нажатии."""

    label: str
    action: str


Rows = tuple[tuple[Button, ...], ...]
HOME = ((Button("Главное меню", "/start"),),)
CANCEL = ((Button("Отмена", "/start"),),)
WELCOME_KEYS = (
    (Button("Войти по почте", "/email"),),
    (Button("Подключить через другой бот", "/pair"),),
    (Button("Создать новый аккаунт", "/register"),),
)
MAIN = (
    (Button("Создать КП", "/new"), Button("Мои КП", "/history")),
    (Button("Мой профиль", "/profile"), Button("Лимиты", "/limits")),
    (Button("Настройки", "/settings"), Button("Вход на сайт", "/login")),
)
FIELDS = {
    "last_name": "Фамилия",
    "first_name": "Имя",
    "middle_name": "Отчество",
    "phone": "Телефон",
    "telegram": "Telegram",
    "max_contact": "MAX",
}
STATUS = {
    Status.QUEUED: "В очереди",
    Status.PROCESSING: "В работе",
    Status.READY: "Готово",
    Status.FAILED: "Ошибка",
}


@dataclass(frozen=True)
class Screen:
    """Передаёт текст, кнопки и при необходимости готовый документ."""

    text: str
    rows: Rows = HOME
    pdf: bytes | None = None
    filename: str = "offer.pdf"


@dataclass(frozen=True)
class Step:
    """Задаёт ожидаемый ввод личного диалога."""

    action: str
    argument: str = ""


@dataclass(frozen=True)
class Connections:
    """Различает подтверждённую почту и привязки мессенджеров."""

    email: str | None
    providers: frozenset[str]


def price(value: str) -> Decimal | None:
    """Принимает положительные рубли с точностью до копейки в пределах поля БД."""
    cleaned = value.strip().replace(",", ".")
    if not re.fullmatch(
        r"(?:[0-9]{1,10}|[0-9]{1,3}(?:[ \u00a0][0-9]{3}){1,3})(?:\.[0-9]{1,2})?",
        cleaned,
    ):
        return None
    amount = Decimal("".join(cleaned.split()))
    return amount if 0 < amount <= Decimal("9999999999.99") else None


def profile_view(profile: AccountProfile, links: Connections) -> Screen:
    """Показывает контакты и отдельный переход к настройкам доступа."""
    lines = ["Мой профиль", f"Почта: {links.email or 'не подключена'}"]
    keys = []
    for field, label in FIELDS.items():
        lines.append(f"{label}: {getattr(profile, field) or '—'}")
        keys.append(Button(label, "/edit " + field))
    lines.append("\nВыберите поле для изменения. Контакты не меняют способы входа.")
    rows = tuple(tuple(keys[i : i + 2]) for i in range(0, len(keys), 2))
    return Screen("\n".join(lines), rows + ((Button("Способы входа", "/settings"),),) + HOME)


def title(q: Quote) -> str:
    """Отличает автомобили без распознанной марки коротким номером заявки."""
    vehicle = " ".join(str(x) for x in (q.vehicle_make, q.vehicle_model, q.vehicle_year) if x)
    return f"{vehicle or q.platform} · {q.id.hex[:6]}"


def history_view(quotes: list[Quote]) -> Screen:
    """Показывает пять карточек и курсор продолжения."""
    rows: Rows = tuple(
        (Button(f"{STATUS[q.status]} · {title(q)}"[:56], f"/show {q.id}"),) for q in quotes[:5]
    )
    if len(quotes) > 5:
        rows += ((Button("Дальше →", f"/history {quotes[4].id}"),),)
    return Screen("Мои КП · выберите заявку" if quotes else "Заявок пока нет.", rows + HOME)


def card(q: Quote, pdf: bytes | None = None) -> Screen:
    """Предлагает действия по текущему статусу, не раскрывая путь к файлу."""
    created = q.created_at.astimezone(ZoneInfo(QUOTE_QUOTA_TIMEZONE))
    amount = (
        f"{q.manual_price_rub:,.2f} ₽".replace(",", " ") if q.manual_price_rub else "Авторасчёт"
    )
    lines = [title(q), f"{created:%d.%m.%Y %H:%M} · {STATUS[q.status]}", amount, q.url[:500]]
    if q.request_source:
        labels = {"telegram": "Telegram", "max": "MAX", "browser": "Браузер"}
        lines.append(f"Источник: {labels[q.request_source]}")
    rows: Rows = ()
    if q.status == Status.READY:
        rows = ((Button("Скачать PDF", f"/pdf {q.id}"), Button("На почту", f"/mail {q.id}")),)
    if q.status == Status.FAILED:
        lines.append((q.error or "Не удалось создать КП")[:300])
        rows += ((Button("Повторить", f"/retry {q.id}"),),)
    if q.status in (Status.READY, Status.FAILED):
        rows += (
            (Button("Изменить цену", f"/price {q.id}"), Button("Создать заново", f"/copy {q.id}")),
        )
    rows += ((Button("Обновить", f"/show {q.id}"), Button("Мои КП", "/history")),)
    return Screen("\n".join(lines), rows + HOME, pdf, f"offer-{q.id}.pdf")


def identifier(value: str) -> UUID | None:
    """Отбрасывает испорченные идентификаторы старых кнопок."""
    try:
        return UUID(value)
    except ValueError:
        return None
