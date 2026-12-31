"""Проверка входящих событий личных чатов для вебхуков и polling."""

from pydantic import BaseModel, Field

from app.accounts.channels import Chat, Provider


class Peer(BaseModel):
    """Описывает идентификатор участника или тип диалога."""

    id: int | None = None
    user_id: int | None = None
    type: str | None = None
    chat_type: str | None = None
    is_bot: bool = False


class Content(BaseModel):
    """Содержит идентификатор и текст сообщения MAX."""

    mid: str
    text: str | None = None


class Message(BaseModel):
    """Выделяет нужные поля входящего сообщения."""

    author: Peer | None = Field(default=None, alias="from")
    sender: Peer | None = None
    recipient: Peer | None = None
    chat: Peer | None = None
    text: str | None = None
    body: Content | None = None


class Callback(BaseModel):
    """Объединяет данные кнопки и отправителя двух платформ."""

    id: str | None = None
    callback_id: str | None = None
    author: Peer | None = Field(default=None, alias="from")
    user: Peer | None = None
    message: Message | None = None
    data: str | None = None
    payload: str | None = None


class Update(BaseModel):
    """Отбрасывает группы, ботов и события без отправителя."""

    callback_query: Callback | None = None
    callback: Callback | None = None
    update_id: int | None = None
    update_type: str | None = None
    message: Message | None = None
    user: Peer | None = None
    timestamp: int | None = None
    payload: str | None = None

    def parse(self, provider: Provider) -> tuple[Chat, str, str] | None:
        """Возвращает только личную команду и устойчивый ключ доставки."""
        m = self.message
        if provider == "telegram" and self.callback_query:
            cb = self.callback_query
            if (
                cb.id
                and cb.author
                and cb.author.id
                and not cb.author.is_bot
                and cb.message
                and cb.message.chat
                and cb.message.chat.type == "private"
                and cb.message.chat.id == cb.author.id
                and cb.data
            ):
                return Chat(provider, cb.author.id), "cb:" + cb.id, cb.data
            return None
        if provider == "max" and self.update_type == "message_callback" and self.callback:
            cb = self.callback
            if (
                cb.callback_id
                and cb.user
                and cb.user.user_id
                and not cb.user.is_bot
                and m
                and m.recipient
                and m.recipient.chat_type == "dialog"
                and cb.payload
            ):
                return Chat(provider, cb.user.user_id), "cb:" + cb.callback_id, cb.payload
            return None
        if provider == "telegram":
            if (
                m
                and m.chat
                and m.chat.type == "private"
                and m.author
                and not m.author.is_bot
                and m.author.id
                and m.author.id == m.chat.id
                and m.text
                and self.update_id is not None
            ):
                command = "/login" if m.text.strip() == "/start login" else m.text
                return Chat(provider, m.author.id), str(self.update_id), command
        elif (
            self.update_type == "bot_started"
            and self.user
            and self.user.user_id
            and not self.user.is_bot
            and self.timestamp
        ):
            return (
                Chat(provider, self.user.user_id),
                f"start:{self.user.user_id}:{self.timestamp}",
                "/login" if self.payload == "login" else "/start",
            )
        elif (
            self.update_type == "message_created"
            and m
            and m.recipient
            and m.recipient.chat_type == "dialog"
            and m.sender
            and not m.sender.is_bot
            and m.sender.user_id
            and m.body
            and m.body.text
        ):
            return Chat(provider, m.sender.user_id), m.body.mid, m.body.text
        return None
