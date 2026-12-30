"""Доставка ответов в личные чаты без записи секретных URL в журнал."""

import json
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlsplit

from app.accounts.channels import Chat, Provider
from app.core.config import Settings


class DeliveryFailed(Exception):
    """Платформа не подтвердила отправку сообщения."""


class BotDelivery:
    """Разделяет настройки личных ботов и служебных уведомлений."""

    def __init__(self, settings: Settings) -> None:
        """Принимает параметры развёртывания."""
        self.settings = settings

    def credentials(self, provider: Provider) -> tuple[str, str]:
        """Отключает вебхук без токена или секрета."""
        s = self.settings
        if provider == "telegram":
            return (
                "X-Telegram-Bot-Api-Secret-Token",
                s.channel_telegram_secret.get_secret_value() if s.channel_telegram_token else "",
            )
        return (
            "X-Max-Bot-Api-Secret",
            s.channel_max_secret.get_secret_value() if s.channel_max_token else "",
        )

    def send(self, chat: Chat, message: str) -> None:
        """Отправляет ответ по HTTPS без перенаправлений."""
        s = self.settings
        headers = {"Content-Type": "application/json"}
        data: dict[str, str | int] = {"text": message}
        if chat.provider == "telegram":
            host = s.channel_telegram_url
            path = f"/bot{s.channel_telegram_token.get_secret_value()}/sendMessage"
            data["chat_id"] = chat.subject
        else:
            host = s.channel_max_url
            path = f"/messages?user_id={chat.subject}"
            headers["Authorization"] = s.channel_max_token.get_secret_value()
        client = HTTPSConnection(urlsplit(str(host)).netloc, timeout=10)
        try:
            client.request("POST", path, json.dumps(data), headers)
            response = client.getresponse()
            if not 200 <= response.status < 300:
                raise DeliveryFailed
        except (OSError, HTTPException) as exc:
            raise DeliveryFailed from exc
        finally:
            client.close()
