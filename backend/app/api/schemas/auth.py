"""HTTP-схемы входа и сессии."""

import re
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.accounts.profile_fields import (
    normalize_max_contact,
    normalize_name,
    normalize_phone,
    normalize_telegram,
)
from app.core.security import normalize_email


class LoginBody(BaseModel):
    """Передаёт учётные данные для входа.

    :ivar email: Адрес электронной почты.
    :ivar password: Пароль для проверки учётных данных.
    """

    email: str = Field(min_length=1, max_length=254)
    password: str = Field(min_length=1, max_length=1024)


class VerificationAddress(BaseModel):
    """Содержит адрес для отправки письма с подтверждением.

    :ivar email: Адрес электронной почты.
    """

    email: str = Field(min_length=3, max_length=254)

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str) -> str:
        """Принимает один адрес SMTP без имён, комментариев и управляющих символов.

        :param value: Исходное значение для проверки.
        :returns: Проверенный адрес почты.
        :raises ValueError: Укажите корректный email.
        """
        value = normalize_email(value)
        local, _, domain = value.partition("@")
        atom = r"[a-z0-9!#$%&'*+/=?^_`{|}~-]+"
        label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
        if (
            len(local) > 64
            or not re.fullmatch(rf"{atom}(?:\.{atom})*", local)
            or not re.fullmatch(rf"{label}(?:\.{label})+", domain)
        ):
            raise ValueError("Укажите корректный email")
        return value


class RegistrationBody(VerificationAddress):
    """Начинает регистрацию; старые клиенты могут передать пароль прежнего формата.

    :ivar password: Пароль для проверки учётных данных.
    """

    password: str | None = Field(default=None, min_length=12, max_length=1024, deprecated=True)


class ConfirmEmailBody(BaseModel):
    """Принимает токен из письма и пароль, заданный владельцем адреса.

    :ivar token: Токен подтверждения операции.
    :ivar password: Пароль для проверки учётных данных.
    """

    token: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$", min_length=43, max_length=43)
    password: str = Field(min_length=12, max_length=1024)


class ResetPasswordBody(ConfirmEmailBody):
    """Передаёт токен восстановления и новый пароль."""


class VerificationResponse(BaseModel):
    """Подтверждает завершение операции без раскрытия состояния чужого аккаунта.

    :ivar ok: Признак успешного завершения.
    """

    ok: bool


class LoginResponse(BaseModel):
    """Возвращает идентификатор и адрес вошедшего пользователя.

    :ivar id: Уникальный идентификатор записи.
    :ivar email: Адрес электронной почты.
    """

    id: UUID
    email: str


class SessionUserResponse(LoginResponse):
    """Возвращает профиль пользователя с действующими ролями и разрешениями.

    :ivar roles: Назначенные роли.
    :ivar permissions: Разрешения пользователя.
    """

    roles: list[str]
    permissions: list[str]


class ProfileResponse(BaseModel):
    """Возвращает имя и контактные данные текущего пользователя.

    :ivar first_name: Имя пользователя.
    :ivar last_name: Фамилия пользователя.
    :ivar middle_name: Отчество пользователя.
    :ivar phone: Контактный номер телефона.
    :ivar telegram: Контакт в Telegram.
    :ivar max_contact: Контакт в MAX.
    """

    first_name: str | None = None
    last_name: str | None = None
    middle_name: str | None = None
    phone: str | None = None
    telegram: str | None = None
    max_contact: str | None = None


class ProfileBody(ProfileResponse):
    """Заменяет поля профиля и преобразует пустые значения в null.

    :cvar model_config: Параметры проверки и сериализации модели.
    :ivar first_name: Имя пользователя.
    :ivar last_name: Фамилия пользователя.
    :ivar middle_name: Отчество пользователя.
    :ivar phone: Контактный номер телефона.
    :ivar telegram: Контакт в Telegram.
    :ivar max_contact: Контакт в MAX.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    first_name: str | None = Field(default=None, max_length=80)
    last_name: str | None = Field(default=None, max_length=80)
    middle_name: str | None = Field(default=None, max_length=80)
    phone: str | None = Field(default=None, max_length=32)
    telegram: str | None = Field(default=None, max_length=160)
    max_contact: str | None = Field(default=None, max_length=256)

    @field_validator("*")
    @classmethod
    def normalize_field(cls, value: str | None) -> str | None:
        """Отклоняет управляющие символы и сохраняет пустые поля как null.

        :param value: Исходное значение для проверки.
        :returns: Нормализованное поле, если есть, иначе None.
        :raises ValueError: Укажите контакт или имя в одной строке.
        """
        if value and any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError("Укажите контакт или имя в одной строке")
        return value or None

    @field_validator("first_name", "last_name", "middle_name")
    @classmethod
    def validate_name(cls, value: str | None) -> str | None:
        """Проверяет каждую часть ФИО перед сохранением.

        :param value: Исходное значение для проверки.
        :returns: Проверенное имя, если есть, иначе None.
        """
        return normalize_name(value)

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, value: str | None) -> str | None:
        """Приводит введённый телефон к международному формату.

        :param value: Исходное значение для проверки.
        :returns: Проверенный телефон, если есть, иначе None.
        """
        return normalize_phone(value)

    @field_validator("telegram")
    @classmethod
    def validate_telegram(cls, value: str | None) -> str | None:
        """Сохраняет только имя пользователя Telegram.

        :param value: Исходное значение для проверки.
        :returns: Проверенный контакт Telegram, если есть, иначе None.
        """
        return normalize_telegram(value)

    @field_validator("max_contact")
    @classmethod
    def validate_max_contact(cls, value: str | None) -> str | None:
        """Сохраняет только имя пользователя MAX.

        :param value: Исходное значение для проверки.
        :returns: Проверенный контакт MAX, если есть, иначе None.
        """
        return normalize_max_contact(value)


class LogoutResponse(BaseModel):
    """Подтверждает выход из сессии.

    :ivar ok: Признак успешного завершения.
    """

    ok: bool
