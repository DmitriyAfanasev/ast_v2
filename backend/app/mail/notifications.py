"""Признаки служебных писем с кодами входа для воркера и истории почты."""

import re

NO_REPLY_SENDER = r"(?i)^no[._-]?reply@"
LOGIN_CODE_SUBJECT = (
    r"(?i)^\s*((ваш\s+)?(код\s+(подтверждения|входа|для\s+входа)|одноразовый\s+код)"
    r"|(your\s+)?(verification|login|sign-in|one-time)\s+code)"
    r"(\s*[:–-]?\s*[0-9]{4,8})?\s*$"
)


def is_login_notification(
    sender: str,
    subject: str,
) -> bool:
    """Распознаёт письмо с кодом входа по служебному адресу и теме."""
    return bool(re.match(NO_REPLY_SENDER, sender) and re.match(LOGIN_CODE_SUBJECT, subject))
