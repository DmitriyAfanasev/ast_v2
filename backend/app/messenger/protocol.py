"""Контракт между кабинетом AST и локальным процессом Playwright."""

from enum import StrEnum
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Site(StrEnum):
    """Перечисляет профили, которые может открывать оператор."""

    AVITO = "avito"
    DROM = "drom"
    AUTO_RU = "auto_ru"


class Command(BaseModel):
    """Ограничивает команды браузера операциями переписки."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    action: Literal["sync", "open", "close", "listing", "read", "send"]
    site: Site | None = None
    thread: str = Field(default="", max_length=64)
    url: str = Field(default="", max_length=4096)
    text: str = Field(default="", max_length=2000, repr=False)
    revision: str = Field(default="", max_length=64)

    @model_validator(mode="after")
    def check_fields(self) -> Self:
        """Не позволяет передать произвольный адрес или текст в другую операцию."""
        if self.site is None and (self.action != "sync" or self.thread):
            raise ValueError("Выберите площадку")
        if (self.action == "listing") != bool(self.url):
            raise ValueError("Для объявления требуется ссылка")
        if self.action != "sync" and (self.action in ("read", "send")) != bool(self.thread):
            raise ValueError("Проверьте выбранный диалог")
        if (self.action == "send") != bool(self.text) or bool(self.text) != bool(self.revision):
            raise ValueError("Обновите диалог перед отправкой")
        return self


class Thread(BaseModel):
    """Описывает видимую строку списка без адреса личного чата."""

    id: str
    title: str
    subject: str = ""
    preview: str = Field(default="", repr=False)
    time: str = ""
    unread: bool = False


class Account(BaseModel):
    """Показывает фактическое состояние окна и доступные диалоги."""

    site: Site
    state: Literal["closed", "login", "check", "restricted", "ready", "unknown", "error"]
    threads: list[Thread] = Field(default_factory=list)


class Message(BaseModel):
    """Хранит видимое сообщение с направлением, если его пометила площадка."""

    text: str = Field(repr=False)
    direction: Literal["in", "out", "unknown"] = "unknown"
    time: str = ""


class Dialog(BaseModel):
    """Описывает открытый чат, доступность ответа и версию для однократной отправки."""

    site: Site
    thread: str
    messages: list[Message]
    revision: str = ""


class Snapshot(BaseModel):
    """Передаёт видимые данные площадок без токенов, паролей и HTML."""

    accounts: list[Account]
    dialog: Dialog | None = None
    notice: str = ""
    sent: bool = False


class Task(BaseModel):
    """Передаёт одну команду с идентификатором доставки."""

    id: UUID
    command: Command


class Pairing(BaseModel):
    """Передаёт одноразовый код подключения вне адресной строки."""

    code: str = Field(min_length=32, max_length=32, repr=False)


class Connection(BaseModel):
    """Выдаёт ключ локальному процессу и разделяет профили пользователей AST."""

    owner: UUID
    token: str = Field(repr=False)
