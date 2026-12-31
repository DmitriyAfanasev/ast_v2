"""Отправляет письма для учётных записей через рабочий SMTP."""

import asyncio
import logging
from email.message import EmailMessage
from email.utils import make_msgid
from typing import Literal

from app.accounts.bot_views import Screen
from app.accounts.errors import VerificationUnavailable
from app.accounts.password_recovery import RESET_TTL_MINUTES
from app.accounts.registration import LINK_TTL_HOURS
from app.core.config import Settings
from app.services.mailbox import Mailbox, RetryableSendError

log = logging.getLogger(__name__)


class SmtpVerificationMail:
    """Собирает письмо и использует SMTP без чтения входящих писем.

    :ivar settings: Настройки текущего процесса.
    """

    def __init__(self, settings: Settings) -> None:
        """Принимает настройки текущего почтового ящика и публичный адрес сайта.

        :param settings: Настройки приложения.
        """
        self.settings = settings

    def ensure_available(self) -> None:
        """Сообщает об отсутствии адреса сайта или учётных данных SMTP.

        :raises VerificationUnavailable: Подтверждение временно недоступно.
        """
        if not (
            self.settings.auth_public_url
            and self.settings.mail_address
            and self.settings.mail_app_password
        ):
            raise VerificationUnavailable

    async def send_channel_code(
        self,
        email: str,
        provider: str,
        token: str,
        *,
        merge: bool = False,
    ) -> None:
        """Подтверждает подключение бота без передачи пароля."""
        self.ensure_available()
        if merge:
            await self._send(
                email,
                f"Объединение аккаунтов AST Leasing и {provider}",
                f"Бот {provider} получит доступ к этому аккаунту. В него перенесутся КП "
                "и расход лимита. Профиль почтового аккаунта сохранится, дубль отключится. "
                "Только если оба аккаунта ваши, в течение 5 минут отправьте в свой бот команду"
                f"\n\n/merge_confirm {token}",
            )
            return
        await self._send(
            email,
            f"Подключение {provider} к AST Leasing",
            f"Только если вы сами подключаете {provider}, отправьте своему боту "
            f"в течение 5 минут команду ниже. Никому не передавайте код.\n\n/confirm {token}",
        )

    async def send_offer(self, email: str, screen: Screen) -> None:
        """Прикладывает готовый PDF к письму подтверждённому владельцу."""
        self.ensure_available()
        await self._send(email, "Коммерческое предложение AST Leasing", screen.text, screen)

    async def send_verification(self, email: str, token: str) -> None:
        """Отправляет письмо подтверждения со ссылкой на 24 часа.

        :param email: Адрес электронной почты.
        :param token: Токен подтверждения операции.
        """
        url = self._link("verify", token)
        await self._send(
            email,
            "Подтвердите почту — Автоподбор ИИ",
            "Чтобы подтвердить адрес и задать пароль, откройте ссылку:\n\n"
            f"{url}\n\n"
            f"Ссылка действует {LINK_TTL_HOURS} часа. Если вы не регистрировались, проигнорируйте письмо.",
        )

    async def send_password_reset(self, email: str, token: str) -> None:
        """Отправляет письмо для восстановления пароля со ссылкой на 30 минут.

        :param email: Адрес электронной почты.
        :param token: Токен подтверждения операции.
        """
        url = self._link("reset", token)
        await self._send(
            email,
            "Восстановление пароля — Автоподбор ИИ",
            "Чтобы задать новый пароль, откройте ссылку:\n\n"
            f"{url}\n\n"
            f"Ссылка действует {RESET_TTL_MINUTES} минут. Если вы не запрашивали новый пароль, проигнорируйте письмо.",
        )

    def _link(self, mode: Literal["verify", "reset"], token: str) -> str:
        """Подставляет настроенный адрес сайта и держит токен во фрагменте ссылки.

        :param mode: Режим выполнения операции.
        :param token: Токен подтверждения операции.
        :returns: Ссылка для пользователя.
        """
        self.ensure_available()
        return f"{str(self.settings.auth_public_url).rstrip('/')}/auth?mode={mode}#token={token}"

    async def _send(
        self,
        email: str,
        subject: str,
        body: str,
        document: Screen | None = None,
    ) -> None:
        """Формирует письмо и переводит отказ SMTP в ошибку отправки аккаунта.

        :param email: Адрес электронной почты.
        :param subject: Тема письма.
        :param body: Содержимое сообщения.
        :raises VerificationUnavailable: Подтверждение временно недоступно.
        """
        mailbox = Mailbox.from_settings(self.settings)
        message = EmailMessage()
        message["From"] = mailbox.settings.address
        message["To"] = email
        message["Subject"] = subject
        message["Message-ID"] = make_msgid()
        message.set_content(body)
        if document and document.pdf:
            message.add_attachment(
                document.pdf,
                maintype="application",
                subtype="pdf",
                filename=document.filename,
            )
        try:
            await asyncio.to_thread(mailbox.send_prepared, message)
        except (OSError, RetryableSendError) as exc:
            log.warning(
                "Сбой SMTP при отправке письма для аккаунта",
                extra={
                    "event_fields": {"smtp_error": type(exc).__name__},
                },
            )
            raise VerificationUnavailable from exc
