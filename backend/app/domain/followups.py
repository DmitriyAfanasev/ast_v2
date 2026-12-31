"""Правила единственного письма и утреннего списка звонков по КП."""

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from enum import StrEnum
from typing import Literal
from zoneinfo import ZoneInfo

from app.domain.calls import WorkHours
from app.domain.mail_thread import EmailSearchRequest

SAMARA = ZoneInfo("Europe/Samara")
OPEN_FEEDBACK_STATES = (
    "claim_only", "call_pending", "call_ready", "call_open", "list_ready", "list_sending", "listed",
)
type FollowupMode = Literal["off", "control", "live"]
QUESTION = (
    "Добрый день! Удалось ли вам посмотреть коммерческое предложение? "
    "Подошёл ли предложенный автомобиль по вашему запросу? "
    "Если нет, подскажите, что нужно изменить — подберём другой вариант"
)
TEST_MAIL = re.compile(r"(?<!\w)(?:тест\w*|test(?:ing)?\d*|demo|рассылка)(?!\w)", re.I)
SERVICE_MAIL = re.compile(r"^(?:no[._-]?reply|mailer-daemon|postmaster|newsletter|bounce)@", re.I)
RECIPIENT = re.compile(r"^[a-z0-9_.%+'-]+@[a-z0-9_.-]+\.[a-z]{2,63}\Z", re.ASCII)


class FollowupIssue(StrEnum):
    """Причины остановки или переноса напоминания, видимые в сводке.

    :cvar MISMATCH: Несоответствие условиям.
    :cvar SENT: Отправленное письмо.
    :cvar REQUEST: Заявка на подбор.
    :cvar HEADERS: Заголовки письма.
    :cvar MANAGER: Данные менеджера.
    :cvar IMAP: Данные сервера IMAP.
    """

    MISMATCH = "КП требует исправления"
    SENT = "Проверьте исходящую ветку и адрес"
    REQUEST = "Проверьте заявку и ответы"
    HEADERS = "Ошибка заголовков"
    MANAGER = "Не удалось подтвердить адрес лизинг-менеджера"
    IMAP = "Сбой сверки IMAP"


@dataclass(frozen=True)
class FollowupThread:
    """Идентификаторы исходной заявки и подтверждённых исходящих в одной ветке.

    :ivar uid: Номер письма в текущем поколении ящика.
    :ivar validity: Поколение ящика IMAP (UIDVALIDITY).
    :ivar request_id: Идентификатор запроса.
    :ivar offer_id: Идентификатор предложения.
    :ivar first_id: Идентификатор первого сообщения.
    :ivar recipient: Адрес получателя.
    :ivar subject: Тема письма.
    :ivar original_sender: Отправитель исходного письма.
    """

    uid: int
    validity: int
    request_id: str
    offer_id: str
    first_id: str | None
    recipient: str
    subject: str
    original_sender: str = ""

    @property
    def chain(self) -> tuple[str, ...]:
        """Перечисляет письма от заявки до последнего подтверждённого касания.

        :returns: Идентификаторы писем цепочки.
        """
        return (self.request_id, self.offer_id) + ((self.first_id,) if self.first_id else ())


@dataclass(frozen=True)
class FollowupCandidate:
    """Снимок заявки и курсора для сверки без удержания транзакции во время IMAP.

    :ivar thread: Цепочка писем для повторного обращения.
    :ivar cursor: Позиция продолжения выборки.
    :ivar sent: Время отправки письма.
    :ivar vehicle: Обозначение автомобиля.
    :ivar mismatch: Обнаруженное расхождение.
    """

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
    """Исключает неполное КП, ошибку подготовки и известное превышение бюджета.

    :param vehicle: Обозначение автомобиля.
    :param processing_error: Описание ошибки обработки.
    :param summary: Краткое описание результата.
    :param response: Ответ внешнего сервиса.
    :returns: True, если требуется исправление.
    """
    return (
        not vehicle.strip()
        or bool(processing_error)
        or "выше бюджета" in (summary or "").casefold()
        or "не удалось подготовить кп" in (response or "").casefold()
    )


@dataclass(frozen=True)
class FollowupPolicy:
    """Ограничивает запуск датой отправки КП и адресом контрольного клиента.

    :ivar mailbox: Почтовый ящик для операции.
    :ivar mode: Режим сопровождения заявок.
    :ivar since: Начало периода выборки.
    :ivar control: Контрольный адрес.
    """

    mailbox: str = ""
    mode: FollowupMode = "off"
    since: date | None = None
    control: str = ""

    def enabled(self, mailbox: str) -> bool:
        """Разрешает только настроенный ящик и однозначный режим отправки.

        :param mailbox: Почтовый ящик для операции.
        :returns: True, если режим включён.
        """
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
        """Исключает тесты и служебные адреса, никогда не перенаправляет контрольные письма.

        :param mailbox: Почтовый ящик для операции.
        :param sender: Адрес отправителя письма.
        :param subject: Тема письма.
        :param body: Содержимое сообщения.
        :returns: True, если адрес допускает повторную отправку.
        """
        target = sender.casefold()
        if not self.enabled(mailbox) or target == mailbox or SERVICE_MAIL.match(target):
            return False
        if not RECIPIENT.fullmatch(target):
            return False
        if self.control:
            return target == self.control
        return not TEST_MAIL.search(f"{target} {subject} {body}")

    def recipient(self, sender: str, request: EmailSearchRequest) -> str | None:
        """Для пересылки требует поле «От», контрольный режим оставляет только тестовый ящик.

        :param sender: Адрес отправителя письма.
        :param request: Заявка на подбор из переписки.
        :returns: Адрес получателя, если есть, иначе None.
        """
        if not self.accepts(self.mailbox, sender, request.subject, request.body):
            return None
        if self.control:
            return self.control
        manager = request.manager_email() if request.is_forwarded() else sender.casefold()
        if manager and self.accepts(self.mailbox, manager, request.subject, request.body):
            return manager
        return None


def reminder_due(
    sent: datetime,
    first: datetime | None,
    pause: bool,
    hours: WorkHours,
) -> datetime:
    """Назначает письмо на 17:00, после отправки возвращает срок попадания в список звонков.

    :param sent: Время отправки письма.
    :param first: Первый элемент последовательности.
    :param pause: Пауза между попытками.
    :param hours: Рабочий календарь.
    :returns: Срок следующего действия.
    :raises ValueError: Для расписания нужен часовой пояс.
    """
    if sent.utcoffset() is None or (first is not None and first.utcoffset() is None):
        raise ValueError("Для расписания нужен часовой пояс")
    if first is None:
        cutoff = datetime.combine(sent.astimezone(SAMARA).date(), time(17), SAMARA)
        return cutoff if sent <= cutoff else cutoff + timedelta(days=1)
    day = first.astimezone(SAMARA).date() + timedelta(days=2 if pause else 1)
    while not hours.is_workday(day):
        day += timedelta(days=1)
    return datetime.combine(day, time(9), SAMARA)


def reminder_text(vehicle: str, sent: datetime) -> str:
    """Указывает модель и время отправки КП по Самаре в единственном напоминании.

    :param vehicle: Обозначение автомобиля.
    :param sent: Время отправки письма.
    :returns: Текст напоминания.
    """
    return f"{QUESTION}.\n\nКП от {sent.astimezone(SAMARA):%d.%m.%Y %H:%M} — {vehicle}"


def replacement_requested(body: str) -> bool:
    """Выделяет явные запросы замены в новой части письма для отчёта.

    :param body: Содержимое сообщения.
    :returns: True, если запрошена замена.
    """
    return bool(
        re.search(
            r"\b(?:замен(?:ите|ить|у|а)|подберите друг\w*|друг(?:ой|ую|ие) (?:вариант|авто|машин)\w*"
            r"|не подход\w*|не подош\w*|не соответств\w*)\b",
            body,
            re.I,
        )
    )
