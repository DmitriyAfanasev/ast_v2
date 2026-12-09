"""Интерфейсы для HTTP-сессий и управления учётными записями."""

from typing import Protocol
from uuid import UUID

from app.accounts.models import AccountIdentity, AccountProfile, SessionUser


class SessionAccounts(Protocol):
    """Проверяет учётные данные и управляет сессиями."""

    async def authenticate(
        self,
        email: str,
        password: str,
    ) -> AccountIdentity | None:
        """Проверяет пароль и возвращает аккаунт, если вход разрешён."""
        ...

    async def create_session(
        self,
        user_id: UUID,
        old_session: str | None = None,
    ) -> str:
        """Создаёт сессию и аннулирует переданную старую сессию."""
        ...

    async def get_user(
        self,
        session: str,
    ) -> SessionUser | None:
        """Возвращает активного пользователя действующей сессии."""
        ...

    async def delete_session(
        self,
        session: str,
    ) -> None:
        """Аннулирует сессию, если она существует."""
        ...


class AccountProfiles(Protocol):
    """Читает и сохраняет контакты активного аккаунта."""

    async def get_profile(
        self,
        user_id: UUID,
    ) -> AccountProfile | None:
        """Возвращает профиль, если аккаунт существует и активен."""
        ...

    async def save_profile(
        self,
        user_id: UUID,
        profile: AccountProfile,
    ) -> AccountProfile | None:
        """Заменяет личные поля и возвращает сохранённый профиль активного аккаунта."""
        ...


class AccountAdministration(Protocol):
    """Создаёт учётные записи и управляет назначением ролей."""

    async def create_user(
        self,
        email: str,
        password: str,
    ) -> AccountIdentity:
        """Создаёт учётную запись с ролью пользователя."""
        ...

    async def set_role(
        self,
        email: str,
        role: str,
        grant: bool,
    ) -> None:
        """Идемпотентно назначает или отзывает роль."""
        ...
