"""Правила двух касаний по почтовой заявке АСТ."""

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from app.domain.calls import WorkHours

SAMARA = ZoneInfo("Europe/Samara")
type FollowupMode = Literal["off", "control", "live"]
QUESTION = (
    "Добрый день! Подошёл ли предложенный автомобиль по вашему запросу? "
    "Если нет, подскажите, что нужно изменить — подберём другой вариант"
)
_TEST = re.compile(r"(?<!\w)(?:тест\w*|test(?:ing)?\d*|demo|рассылка)(?!\w)", re.I)
_SERVICE = re.compile(r"^(?:no[._-]?reply|mailer-daemon|postmaster|newsletter|bounce)@", re.I)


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
        if not self.enabled(mailbox) or target == mailbox or _SERVICE.match(target):
            return False
        if not re.fullmatch(r"[\w.%+'-]+@[\w.-]+\.[a-z]{2,63}", target, re.ASCII):
            return False
        if self.control:
            return target == self.control
        return not _TEST.search(f"{target} {subject} {body}")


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


def reminder_text(vehicle: str, sent: datetime) -> str:
    """Идентифицирует версию КП по модели и местному времени фактической отправки."""
    return f"{QUESTION}.\n\nКП от {sent.astimezone(SAMARA):%d.%m.%Y %H:%M} — {vehicle}"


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
