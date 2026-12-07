"""HTTP-схемы входа и сессии."""

from uuid import UUID

from pydantic import BaseModel, Field


class LoginBody(BaseModel):
    """Передаёт учётные данные для входа."""

    email: str = Field(min_length=1, max_length=254)
    password: str = Field(min_length=1, max_length=1024)


class LoginResponse(BaseModel):
    """Возвращает идентификатор и адрес вошедшего пользователя."""

    id: UUID
    email: str


class SessionUserResponse(LoginResponse):
    """Возвращает профиль пользователя с действующими ролями и разрешениями."""

    roles: list[str]
    permissions: list[str]


class LogoutResponse(BaseModel):
    """Подтверждает выход из сессии."""

    ok: bool
