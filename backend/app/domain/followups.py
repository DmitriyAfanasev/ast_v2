"""Правила двух касаний по почтовой заявке АСТ."""

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from enum import StrEnum
from typing import Literal
from zoneinfo import ZoneInfo

from app.domain.calls import WorkHours

SAMARA = ZoneInfo("Europe/Samara")
OPEN_FEEDBACK_STATES = ("claim_only", "call_pending", "call_ready", "call_open")
type FollowupMode = Literal["off", "control", "live"]
QUESTION = (
    "Добрый день! Подошёл ли предложенный автомобиль по вашему запросу? "
    "Если нет, подскажите, что нужно изменить — подберём другой вариант"
)
SECOND_QUESTION = (
    "Добрый день! Удалось ли вам посмотреть предложение? "
    "Если запрос ещё актуален, подскажите, подходит ли автомобиль "
    "или стоит подобрать другой вариант"
)
TEST_MAIL = re.compile(r"(?<!\w)(?:тест\w*|test(?:ing)?\d*|demo|рассылка)(?!\w)", re.I)
SERVICE_MAIL = re.compile(r"^(?:no[._-]?reply|mailer-daemon|postmaster|newsletter|bounce)@", re.I)
RECIPIENT = re.compile(r"^[a-z0-9_.%+'-]+@[a-z0-9_.-]+\.[a-z]{2,63}\Z", re.ASCII)


class FollowupIssue(StrEnum):
    """Причины остановки или переноса касания, видимые в сводке."""

    MISMATCH = "КП требует исправления"
    SENT = "Проверьте исходящую ветку и адрес"
    REQUEST = "Проверьте заявку и ответы"
    HEADERS = "Ошибка заголовков"
    IMAP = "Сбой сверки IMAP"


@dataclass(frozen=True)
class FollowupThread:
    """Идентификаторы исходной заявки и подтверждённых исходящих в одной ветке."""

    uid: int
    validity: int
    request_id: str
    offer_id: str
    first_id: str | None
    recipient: str
    subject: str

    @property
    def chain(self) -> tuple[str, ...]:
        """Перечисляет письма от заявки до последнего подтверждённого касания."""
        return (self.request_id, self.offer_id) + ((self.first_id,) if self.first_id else ())


@dataclass(frozen=True)
class FollowupCandidate:
    """Снимок заявки и курсора для сверки без удержания транзакции во время IMAP."""

    thread: FollowupThread
    cursor: int
    sent: datetime
    vehicle: str
    mismatch: bool


def needs_correction(
    vehicle: str,
    processing_error: str | None,
    summary: str | None,
    response: str | None,
) -> bool:
    """Исключает неполное КП, ошибку подготовки и известное превышение бюджета."""
    return (
        not vehicle.strip()
        or bool(processing_error)
        or "выше бюджета" in (summary or "").casefold()
        or "не удалось подготовить кп" in (response or "").casefold()
    )


@dataclass(frozen=True)
class FollowupPolicy:
    """Ограничивает запуск датой отправки КП и адресом контрольного клиента."""

    mailbox: str = ""
    mode: FollowupMode = "off"
    since: date | None = None
    control: str = ""

    def enabled(self, mailbox: str) -> bool:
        """Разрешает только настроенный ящик и однозначный режим отправки."""
        if not mailbox or mailbox != self.mailbox or self.since is None:
            return False
        return (self.mode == "control" and bool(self.control)) or (
            self.mode == "live" and not self.control
        )

    def accepts(
        self,
        mailbox: str,
        sender: str,
        subject: str,
        body: str,
    ) -> bool:
        """Исключает тесты и служебные адреса, никогда не перенаправляет контрольные письма."""
        target = sender.casefold()
        if not self.enabled(mailbox) or target == mailbox or SERVICE_MAIL.match(target):
            return False
        if not RECIPIENT.fullmatch(target):
            return False
        if self.control:
            return target == self.control
        return not TEST_MAIL.search(f"{target} {subject} {body}")


def reminder_due(
    sent: datetime,
    first: datetime | None,
    pause: bool,
    hours: WorkHours,
) -> datetime:
    """Назначает первое касание на ближайшие 17:00, второе на рабочий день после первого."""
    if sent.utcoffset() is None or (first is not None and first.utcoffset() is None):
        raise ValueError("Для расписания нужен часовой пояс")
    if first is None:
        cutoff = datetime.combine(sent.astimezone(SAMARA).date(), time(17), SAMARA)
        return cutoff if sent <= cutoff else cutoff + timedelta(days=1)
    day = first.astimezone(SAMARA).date() + timedelta(days=2 if pause else 1)
    while not hours.is_workday(day):
        day += timedelta(days=1)
    return datetime.combine(day, time(17), SAMARA)


def reminder_text(vehicle: str, sent: datetime, *, second: bool = False) -> str:
    """Выбирает вопрос для касания и указывает модель и время отправки КП по Самаре."""
    question = SECOND_QUESTION if second else QUESTION
    return f"{question}.\n\nКП от {sent.astimezone(SAMARA):%d.%m.%Y %H:%M} — {vehicle}"


def replacement_requested(body: str) -> bool:
    """Выделяет явные запросы замены в новой части письма для отчёта."""
    return bool(
        re.search(
            r"\b(?:замен(?:ите|ить|у|а)|подберите друг\w*|друг(?:ой|ую|ие) (?:вариант|авто|машин)\w*"
            r"|не подход\w*|не подош\w*|не соответств\w*)\b",
            body,
            re.I,
        )
    )
