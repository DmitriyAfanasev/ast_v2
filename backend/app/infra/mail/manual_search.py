"""Уведомления о необходимости ручного поиска."""

import logging
from html import escape

import httpx

from app.core.config import Settings
from app.infra.telegram import TelegramBot, TelegramUnavailable, telegram_target
from app.mail.messages import IncomingMail

log = logging.getLogger("app.mail.worker")


async def notify_manual_search(
    settings: Settings,
    message: IncomingMail,
    summary: str,
) -> None:
    """Сообщает в служебный Telegram-чат о заявке без подходящего предложения.

    :param settings: Настройки приложения.
    :param message: Входящее письмо с заголовками и текстом.
    :param summary: Краткое описание результата.
    """
    token = settings.telegram_bot_token.get_secret_value()
    chat_id = settings.telegram_manual_search_chat_id
    if not token or not chat_id:
        log.info("Telegram manual-search notification is not configured")
        return
    if telegram_target(chat_id) == telegram_target(settings.telegram_reports_chat_id):
        return
    text = (
        "<b>Нужен ручной поиск автомобиля</b>\n"
        f"Заявка: {escape(message.subject or '(без темы)')}\n\n"
        f"{escape(summary)}\n\n"
        "Подходящего автомобиля в наличии не нашлось. Проверьте вручную."
    )
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            await TelegramBot(client, settings.telegram_bot_token).send(chat_id, text)
    except TelegramUnavailable:
        log.warning("Telegram manual-search notification failed for UID %s", message.uid)
