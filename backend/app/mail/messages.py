"""Письма и данные захвата, независимые от транспорта и сессии БД."""

from dataclasses import dataclass
from datetime import datetime
from typing import TypedDict
from uuid import UUID

from app.mail.review import OfferBatch


class DueMail(TypedDict):
    """Идентификатор письма, готового к захвату для отправки или сверки.

    :ivar message_id: Message-ID входящего письма, по которому выбирается ответ.
    """

    message_id: str


@dataclass(frozen=True)
class IncomingMail:
    """Содержит разобранное входящее письмо.

    :ivar uid: Номер письма IMAP в текущем поколении ящика.
    :ivar sender: Адрес отправителя из заголовка From.
    :ivar subject: Тема письма или пустая строка при отсутствии темы.
    :ivar message_id: Идентификатор входящего письма для учёта повторной доставки.
    :ivar text: Текст письма после разбора обычной или HTML-части.
    :ivar automated: Признак автоматического сообщения или рассылки.
    :ivar parse_error: Признак неудачного разбора, исключающий автоматическую обработку.
    :ivar references: Ссылки на предыдущие письма цепочки для распознавания ответа.
    :ivar received_at: Время получения на сервере или None, если оно неизвестно.
    :ivar participants: Адреса участников, найденные в переписке, без повторов.
    :ivar delivery_failure: Признак сообщения о неудачной доставке.
    :ivar unsafe_followup: Признак риска при автоматическом продолжении переписки.
    :ivar direct_recipients: Адреса из заголовка To в нижнем регистре.
    """

    uid: int
    sender: str
    subject: str
    message_id: str
    text: str
    automated: bool = False
    parse_error: bool = False
    references: str = ""
    received_at: datetime | None = None
    participants: tuple[str, ...] = ()
    delivery_failure: bool = False
    unsafe_followup: bool = False
    direct_recipients: tuple[str, ...] = ()


@dataclass(frozen=True)
class OutgoingMail:
    """Содержит сохранённое письмо и условия повторной отправки после захвата.

    :ivar message_id: Message-ID исходного обращения, связывающий ответ с заявкой.
    :ivar uid: Номер исходного письма для установки флага прочтения.
    :ivar validity: Значение UIDVALIDITY ящика, в котором действителен uid.
    :ivar message: Сериализованный ответ с заголовками и вложениями для отправки.
    :ivar attempts: Число учтённых неудачных попыток для расчёта задержки повтора.
    :ivar check_sent: Требуется ли сверить отправленные письма перед повтором.
    :ivar resend_attempted: Зарезервирован ли уже единственный повтор после сверки.
    """

    message_id: str
    uid: int
    validity: int
    message: bytes
    attempts: int
    check_sent: bool
    resend_attempted: bool


@dataclass(frozen=True)
class ClaimedMail:
    """Содержит захваченное письмо, поколение ящика и токен владельца.

    :ivar message: Входящее письмо, переданное на обработку.
    :ivar validity: Поколение IMAP-ящика, в котором получено письмо.
    :ivar token: Идентификатор захвата, защищающий от записи устаревшей попыткой.
    :ivar confirmed_request: Подтвердил ли оператор, что письмо содержит заявку.
    :ivar selected_listing_url: Ссылка ручного выбора одной машины или None.
    :ivar batch: Выбранные позиции предпросмотра или None при отсутствии пакета.
    :ivar documents: Сохранённые PDF в порядке позиций пакета, до подготовки список пуст.
    """

    message: IncomingMail
    validity: int
    token: UUID
    confirmed_request: bool = False
    selected_listing_url: str | None = None
    batch: OfferBatch | None = None
    documents: tuple[bytes, ...] = ()
