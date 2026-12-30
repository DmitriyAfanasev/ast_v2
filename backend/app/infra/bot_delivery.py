"""Доставка ответов в личные чаты без записи секретных URL в журнал."""

import json
import logging
import time
from http.client import HTTPException, HTTPSConnection
from urllib.parse import quote

from httpx import Request

from app.accounts.bot_views import Screen
from app.accounts.channels import Chat, Provider
from app.core.config import Settings


class DeliveryFailed(Exception):
    """Платформа не подтвердила отправку сообщения."""


class BotDelivery:
    """Разделяет настройки личных ботов и служебных уведомлений."""

    def __init__(self, settings: Settings) -> None:
        """Принимает параметры развёртывания."""
        self.settings = settings

    def allowed(self, chat: Chat) -> bool:
        """Ограничивает доступ к пилотному кабинету, не затрагивая группу и MAX."""
        return chat.provider != "telegram" or self.settings.telegram_cabinet_user_id in (
            None,
            chat.subject,
        )

    def credentials(self, provider: Provider) -> tuple[str, str]:
        """Отключает вебхук без токена или секрета."""
        s = self.settings
        if provider == "telegram":
            return (
                "X-Telegram-Bot-Api-Secret-Token",
                s.channel_telegram_secret.get_secret_value()
                if s.channel_telegram_token or s.shared_telegram
                else "",
            )
        return (
            "X-Max-Bot-Api-Secret",
            s.channel_max_secret.get_secret_value() if s.channel_max_token else "",
        )

    def _post(self, request: Request) -> dict[str, object]:
        """Выполняет HTTPS-запрос без журналирования токена и переадресации."""
        if request.url.scheme != "https":
            raise DeliveryFailed
        client = HTTPSConnection(request.url.host, request.url.port, timeout=25)
        try:
            content = request.read()
            client.request(
                "POST",
                request.url.raw_path.decode("ascii"),
                content,
                dict(request.headers),
            )
            response = client.getresponse()
            raw = response.read()
            payload = json.loads(raw) if raw else {}
            if not isinstance(payload, dict):
                raise DeliveryFailed
            if payload.get("code") == "attachment.not.ready":
                raise NotReady
            if not 200 <= response.status < 300 or payload.get("ok") is False:
                raise DeliveryFailed
            return payload
        except (OSError, HTTPException, ValueError) as exc:
            raise DeliveryFailed from exc
        finally:
            client.close()

    def telegram(self, method: str) -> str:
        """Собирает адрес метода бота для личного кабинета."""
        base = str(self.settings.channel_telegram_url).rstrip("/")
        token = self.settings.channel_telegram_token or self.settings.telegram_bot_token
        return f"{base}/bot{token.get_secret_value()}/{method}"

    def maximum(self, path: str, data: dict[str, object]) -> dict[str, object]:
        """Ограничивает передачу заголовка авторизации адресом API MAX."""
        base = str(self.settings.channel_max_url).rstrip("/")
        headers = {"Authorization": self.settings.channel_max_token.get_secret_value()}
        return self._post(Request("POST", base + path, headers=headers, json=data))

    def ack(self, chat: Chat, key: str) -> None:
        """Снимает индикатор кнопки, не отменяя команду при просрочке ответа."""
        try:
            if chat.provider == "telegram":
                self._post(
                    Request(
                        "POST",
                        self.telegram("answerCallbackQuery"),
                        json={"callback_query_id": key},
                    ),
                )
            else:
                self.maximum(
                    "/answers?callback_id=" + quote(key, safe=""),
                    {"notification": "Принято"},
                )
        except DeliveryFailed:
            logging.getLogger(__name__).warning("Не удалось подтвердить кнопку %s", chat.provider)

    def send(self, chat: Chat, screen: Screen) -> None:
        """Передаёт кнопки и документ только владельцу приватного чата."""
        if chat.provider == "telegram":
            keys = [
                [{"text": b.label, "callback_data": b.action} for b in row] for row in screen.rows
            ]
            markup = {"inline_keyboard": keys}
            if screen.pdf:
                self._post(
                    Request(
                        "POST",
                        self.telegram("sendDocument"),
                        data={
                            "chat_id": str(chat.subject),
                            "caption": screen.text[:950],
                            "reply_markup": json.dumps(markup, ensure_ascii=False),
                        },
                        files={"document": (screen.filename, screen.pdf, "application/pdf")},
                    ),
                )
            else:
                self._post(
                    Request(
                        "POST",
                        self.telegram("sendMessage"),
                        json={
                            "chat_id": chat.subject,
                            "text": screen.text,
                            "reply_markup": markup,
                            "link_preview_options": {"is_disabled": True},
                        },
                    ),
                )
            return
        self.send_max(chat, screen)

    def send_max(self, chat: Chat, screen: Screen) -> None:
        """Загружает файл один раз и повторяет публикацию до окончания обработки MAX."""
        keys = [
            [{"type": "callback", "text": b.label, "payload": b.action} for b in row]
            for row in screen.rows
        ]
        attachments: list[dict[str, object]] = []
        if screen.pdf:
            upload = self.maximum("/uploads?type=file", {})
            url = upload.get("url")
            if not isinstance(url, str) or not url.startswith("https://"):
                raise DeliveryFailed
            result = self._post(
                Request(
                    "POST",
                    url,
                    files={"data": (screen.filename, screen.pdf, "application/pdf")},
                ),
            )
            token = result.get("token") or upload.get("token")
            if not isinstance(token, str) or not token:
                raise DeliveryFailed
            attachments.append({"type": "file", "payload": {"token": token}})
        attachments.append({"type": "inline_keyboard", "payload": {"buttons": keys}})
        for delay in (0, 1, 2, 4):
            if delay:
                time.sleep(delay)
            try:
                self.maximum(
                    f"/messages?user_id={chat.subject}",
                    {"text": screen.text, "attachments": attachments},
                )
                return
            except NotReady:
                continue
        raise DeliveryFailed


class NotReady(DeliveryFailed):
    """Файл загружен, но платформа ещё обрабатывает вложение."""
