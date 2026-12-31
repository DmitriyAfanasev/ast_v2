"""Интерфейсы для HTTP-сессий и управления учётными записями."""

from typing import Protocol
from uuid import UUID

from app.accounts.models import AccountIdentity, AccountProfile, SessionUser, SignedInAccount


class SessionAccounts(Protocol):
    """Проверяет учётные данные и управляет сессиями."""

    async def sign_in(
        self,
        email: str,
        password: str,
        old_session: str | None,
    ) -> SignedInAccount | None:
        """Проверяет пароль и создаёт сессию в одной транзакции.

        :param email: Адрес электронной почты.
        :param password: Пароль для проверки учётных данных.
        :param old_session: Прежняя сессия пользователя.
        :returns: Данные пользователя и сессии, если есть, иначе None.
        """
        ...

    async def get_user(self, session: str) -> SessionUser | None:
        """Возвращает активного пользователя действующей сессии.

        :param session: Идентификатор пользовательской сессии.
        :returns: Пользователь текущей сессии, если есть, иначе None.
        """
        ...

    async def delete_session(self, session: str) -> None:
        """Аннулирует сессию, если она существует.

        :param session: Идентификатор пользовательской сессии.
        """
        ...


class AccountProfiles(Protocol):
    """Читает и сохраняет контакты активного аккаунта."""

    async def get_profile(self, user_id: UUID) -> AccountProfile | None:
        """Возвращает профиль, если аккаунт существует и активен.

        :param user_id: Идентификатор пользователя.
        :returns: Профиль пользователя, если есть, иначе None.
        """
        ...

    async def save_profile(self, user_id: UUID, profile: AccountProfile) -> AccountProfile | None:
        """Заменяет личные поля и возвращает сохранённый профиль активного аккаунта.

        :param user_id: Идентификатор пользователя.
        :param profile: Персональные данные пользователя.
        :returns: Профиль пользователя, если есть, иначе None.
        """
        ...


class AccountAdministration(Protocol):
    """Создаёт учётные записи и управляет назначением ролей."""

    async def create_user(self, email: str, password: str) -> AccountIdentity:
        """Создаёт учётную запись с ролью пользователя.

        :param email: Адрес электронной почты.
        :param password: Пароль для проверки учётных данных.
        :returns: Созданная учётная запись.
        """
        ...

    async def set_role(
        self,
        email: str,
        role: str,
        grant: bool,
    ) -> None:
        """Идемпотентно назначает или отзывает роль.

        :param email: Адрес электронной почты.
        :param role: Роль пользователя.
        :param grant: Предоставлять ли право доступа.
        """
        ...
