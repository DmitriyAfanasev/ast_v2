"""Доставка сообщений внутренней группы через Telegram Bot API."""

import json
import re
from dataclasses import dataclass

import httpx
from pydantic import SecretStr


@dataclass(frozen=True)
class TelegramTarget:
    """Адрес чата и необязательная тема форума для Bot API."""

    chat_id: str
    thread_id: int | None = None


def telegram_target(value: str) -> TelegramTarget:
    """Разбирает ID, имя или ссылку на тему, включая ссылку на сообщение внутри неё."""
    value = value.strip()
    link = re.fullmatch(
        r"https://t\.me/(?P<chat>c/[0-9]+|[a-zA-Z][a-zA-Z0-9_]{3,31})"
        r"(?:/(?P<topic>[1-9][0-9]{0,9})(?:/[0-9]+)?)?/?",
        value,
    )
    if not link:
        return TelegramTarget(value)
    chat = link["chat"]
    chat_id = "-100" + chat[2:] if chat.startswith("c/") else "@" + chat
    topic = int(link["topic"] or 1)
    # В общую тему форума Telegram отправляет сообщения без message_thread_id.
    return TelegramTarget(chat_id, topic if topic != 1 else None)


class TelegramUnavailable(Exception):
    """Задаёт задержку в секундах до повторной отправки без раскрытия токена."""

    def __init__(self, retry_after: int = 60) -> None:
        """Принимает паузу, рекомендованную Telegram."""
        super().__init__("Telegram не подтвердил отправку сообщения")
        self.retry_after = retry_after


class TelegramDocumentRejected(Exception):
    """Telegram отклонил загрузку файла, можно отправить текст отдельно."""


def _call_keyboard(label: str, active: bool) -> dict[str, list[list[dict[str, str]]]]:
    """Оставляет у закрытой задачи только кнопку со статусом."""
    rows = [[{"text": label[:64], "callback_data": "claim"}]]
    if active:
        rows.append([
            {"text": "Позвонил", "callback_data": "called"},
            {"text": "Перенести", "callback_data": "postpone"},
        ])
    return {"inline_keyboard": rows}


class TelegramBot:
    """Отправляет сообщения без предварительного просмотра ссылок."""

    def __init__(self, client: httpx.AsyncClient, token: SecretStr) -> None:
        """Использует клиент с временем жизни воркера."""
        self.client = client
        self.token = token

    async def _group_id(self, endpoint: str, chat: str) -> str:
        """Разрешает отправку только в подтверждённую группу или супергруппу."""
        try:
            response = await self.client.post(f"{endpoint}/getChat", json={"chat_id": chat})
        except httpx.HTTPError as error:
            raise TelegramUnavailable() from error
        result = _telegram_result(response)
        if not isinstance(result, dict) or result.get("type") not in ("group", "supergroup"):
            raise TelegramUnavailable()
        group_id = result.get("id")
        if type(group_id) is not int or group_id >= 0:
            raise TelegramUnavailable()
        return str(group_id)

    async def update_call(
        self,
        chat: str,
        message_id: int,
        label: str,
        active: bool,
    ) -> None:
        """Обновляет состояние звонка в группе без повторной публикации."""
        endpoint = f"https://api.telegram.org/bot{self.token.get_secret_value()}"
        group = await self._group_id(endpoint, telegram_target(chat).chat_id)
        try:
            response = await self.client.post(
                f"{endpoint}/editMessageReplyMarkup",
                json={
                    "chat_id": group,
                    "message_id": message_id,
                    "reply_markup": _call_keyboard(label, active),
                },
            )
            if response.status_code == 400 and "message is not modified" in response.text:
                return
            _telegram_result(response)
        except httpx.HTTPError as error:
            raise TelegramUnavailable() from error

    async def send(
        self,
        chat: str,
        text: str,
        *,
        rich: bool = False,
        pdf: bytes | None = None,
        reply_to: int | None = None,
        claim_button: bool = False,
        call_owner: str | None = None,
    ) -> int | None:
        """Отправляет сообщение и возвращает его ID, не раскрывая токен при ошибке."""
        target = telegram_target(chat)
        endpoint = f"https://api.telegram.org/bot{self.token.get_secret_value()}"
        destination: dict[str, str | int | bool] = {
            "chat_id": await self._group_id(endpoint, target.chat_id),
        }
        if target.thread_id:
            destination["message_thread_id"] = target.thread_id
        if reply_to is not None:
            destination["reply_to_message_id"] = reply_to
            destination["allow_sending_without_reply"] = True
        keyboard = {"inline_keyboard": [[{"text": "Взять в работу", "callback_data": "claim"}]]}
        if call_owner is not None:
            label = f"В работе · {call_owner}" if call_owner else "Взять в работу"
            keyboard = _call_keyboard(label, True)
            claim_button = True
        method = "sendRichMessage" if rich else "sendMessage"
        content = (
            {"rich_message": {"html": text}}
            if rich
            else {"parse_mode": "HTML", "text": text, "link_preview_options": {"is_disabled": True}}
        )
        try:
            if pdf:
                response = await self.client.post(
                    f"{endpoint}/sendDocument",
                    data={
                        **destination,
                        "parse_mode": "HTML",
                        "caption": text,
                        **({"reply_markup": json.dumps(keyboard)} if claim_button else {}),
                    },
                    files={"document": ("offer.pdf", pdf, "application/pdf")},
                    timeout=45,
                )
                if response.status_code in (400, 403, 413):
                    raise TelegramDocumentRejected()
            else:
                response = await self.client.post(
                    f"{endpoint}/{method}",
                    json={
                        **destination,
                        **content,
                        **({"reply_markup": keyboard} if claim_button else {}),
                    },
                )
        except httpx.HTTPError as error:
            raise TelegramUnavailable() from error
        result = _telegram_result(response)
        message_id = result.get("message_id") if isinstance(result, dict) else None
        return message_id if type(message_id) is int else None


def _telegram_result(response: httpx.Response) -> object:
    """Извлекает результат Bot API или сообщает срок повтора в секундах."""
    try:
        data = response.json()
    except ValueError as error:
        raise TelegramUnavailable() from error
    if not isinstance(data, dict):
        raise TelegramUnavailable()
    if response.is_success and data.get("ok") is True:
        return data.get("result")
    params = data.get("parameters")
    wait = params.get("retry_after") if isinstance(params, dict) else None
    raise TelegramUnavailable(max(4, wait) if isinstance(wait, int) else 60)
