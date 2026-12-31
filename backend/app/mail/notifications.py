"""Признаки служебных писем и рассылок для воркера и истории почты."""

import re

NO_REPLY_SENDER = r"(?i)^no[._-]?reply@"
LOGIN_CODE_SUBJECT = (
    r"(?i)^\s*((ваш\s+)?(код\s+(подтверждения|входа|для\s+входа)|одноразовый\s+код)"
    r"|(your\s+)?(verification|login|sign-in|one-time)\s+code)"
    r"(\s*[:–-]?\s*[0-9]{4,8})?\s*$"
)


def is_login_notification(sender: str, subject: str) -> bool:
    """Распознаёт письмо с кодом входа по служебному адресу и теме.

    :param sender: Адрес отправителя письма.
    :param subject: Тема письма.
    :returns: True, если распознано уведомление о входе.
    """
    return bool(re.match(NO_REPLY_SENDER, sender) and re.match(LOGIN_CODE_SUBJECT, subject))


def is_tender_digest(sender: str, subject: str) -> bool:
    """Распознаёт прямую рассылку Комтендера по адресу и теме со счётчиком.

    :param sender: Адрес отправителя письма.
    :param subject: Тема письма.
    :returns: True, если распознана подборка тендеров.
    """
    return sender.strip().casefold() == "mailer@kom-tender.ru" and bool(
        re.fullmatch(
            r"Комтендер\s*[-–—]\s*(?:\d+|нет)\s+нов(?:ый|ых)\s+тендер(?:а|ов)?",
            subject.strip(),
            re.I,
        )
    )


def is_service_message(sender: str, subject: str, automated: bool) -> bool:
    """Исключает автоматические письма, коды входа и дайджесты из ручного подбора.

    :param sender: Адрес отправителя письма.
    :param subject: Тема письма.
    :param automated: Признак автоматического письма.
    :returns: True, если письмо служебное.
    """
    return automated or is_login_notification(sender, subject) or is_tender_digest(sender, subject)
