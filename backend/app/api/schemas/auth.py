"""HTTP-схемы входа и сессии."""

from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.security import normalize_email


class LoginBody(BaseModel):
    """Передаёт учётные данные для входа."""

    email: str = Field(min_length=1, max_length=254)
    password: str = Field(min_length=1, max_length=1024)


class RegistrationBody(BaseModel):
    """Содержит адрес и пароль для создания пользовательского аккаунта."""

    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=12, max_length=1024)

    @field_validator("email")
    @classmethod
    def validate_email(
        cls,
        value: str,
    ) -> str:
        """Нормализует адрес и отклоняет некорректный формат."""
        value = normalize_email(value)
        if value.count("@") != 1 or any(char.isspace() for char in value):
            raise ValueError("Укажите корректный email")
        local, domain = value.split("@")
        if not local or not domain or "." not in domain or domain.startswith(".") or domain.endswith("."):
            raise ValueError("Укажите корректный email")
        return value


class LoginResponse(BaseModel):
    """Возвращает идентификатор и адрес вошедшего пользователя."""

    id: UUID
    email: str


class SessionUserResponse(LoginResponse):
    """Возвращает профиль пользователя с действующими ролями и разрешениями."""

    roles: list[str]
    permissions: list[str]


class ProfileResponse(BaseModel):
    """Возвращает имя и контактные данные текущего пользователя."""

    first_name: str | None = None
    last_name: str | None = None
    middle_name: str | None = None
    phone: str | None = None
    telegram: str | None = None
    max_contact: str | None = None


class ProfileBody(ProfileResponse):
    """Заменяет поля профиля и преобразует пустые значения в null."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    first_name: str | None = Field(default=None, max_length=80)
    last_name: str | None = Field(default=None, max_length=80)
    middle_name: str | None = Field(default=None, max_length=80)
    phone: str | None = Field(default=None, max_length=32)
    telegram: str | None = Field(default=None, max_length=160)
    max_contact: str | None = Field(default=None, max_length=256)

    @field_validator("*")
    @classmethod
    def normalize_field(
        cls,
        value: str | None,
    ) -> str | None:
        """Отклоняет управляющие символы и сохраняет пустые поля как null."""
        if value and any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError("Укажите контакт или имя в одной строке")
        return value or None


class LogoutResponse(BaseModel):
    """Подтверждает выход из сессии."""

    ok: bool
