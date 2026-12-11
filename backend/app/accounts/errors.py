"""Ошибки управления учётными записями."""


class AccountAlreadyExists(Exception):
    """Сообщает, что учётная запись с таким адресом уже существует."""


class VerificationUnavailable(Exception):
    """Отправка письма не настроена или почтовый сервер не принял запрос."""


class VerificationSendLimit(Exception):
    """Исчерпан лимит отправки писем подтверждения за последние 24 часа."""


class InvalidVerificationLink(Exception):
    """Ссылка недействительна, просрочена или уже использована."""
