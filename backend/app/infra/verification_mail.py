"""Отправляет письмо подтверждения через SMTP рабочего ящика."""

import asyncio
import logging
from email.message import EmailMessage
from email.utils import make_msgid

from app.accounts.errors import VerificationUnavailable
from app.accounts.registration import LINK_TTL_HOURS
from app.core.config import Settings
from app.services.mailbox import Mailbox, RetryableSendError

log = logging.getLogger(__name__)


class SmtpVerificationMail:
    """Собирает письмо и использует SMTP без чтения входящих писем."""

    def __init__(
        self,
        settings: Settings,
    ) -> None:
        """Принимает настройки текущего почтового ящика и публичный адрес сайта."""
        self.settings = settings

    def ensure_available(self) -> None:
        """Сообщает об отсутствии адреса сайта или учётных данных SMTP."""
        if not (
            self.settings.auth_public_url
            and self.settings.mail_address
            and self.settings.mail_app_password
        ):
            raise VerificationUnavailable

    async def send_verification(
        self,
        email: str,
        token: str,
    ) -> None:
        """Отправляет отдельное письмо со ссылкой, действительной 24 часа."""
        self.ensure_available()
        mailbox = Mailbox.from_settings(self.settings)
        url = f"{str(self.settings.auth_public_url).rstrip('/')}/auth?mode=verify#token={token}"
        message = EmailMessage()
        message["From"] = mailbox.settings.address
        message["To"] = email
        message["Subject"] = "Подтвердите почту — Автоподбор ИИ"
        message["Message-ID"] = make_msgid()
        message.set_content(
            "Чтобы подтвердить адрес и задать пароль, откройте ссылку:\n\n"
            f"{url}\n\n"
            f"Ссылка действует {LINK_TTL_HOURS} часа. Если вы не регистрировались, проигнорируйте письмо.",
        )
        try:
            await asyncio.to_thread(mailbox.send_prepared, message)
        except (OSError, RetryableSendError) as exc:
            log.warning(
                "Сбой SMTP при отправке подтверждения",
                extra={
                    "event_fields": {"smtp_error": type(exc).__name__},
                },
            )
            raise VerificationUnavailable from exc
