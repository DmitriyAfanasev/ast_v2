"""Хранение учётных записей, сессий и ролей в PostgreSQL."""

import asyncio
import logging
from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.accounts.errors import AccountAlreadyExists
from app.accounts.models import AccountIdentity, AccountProfile, SessionUser, SignedInAccount
from app.core.security import (
    DUMMY_HASH,
    hash_password,
    normalize_email,
    session_hash,
    verify_password,
)
from app.infra.models import Channel, LoginAttempt, Role, RolePermission, Session, User, UserRole
from app.infra.session_tokens import issue_session


async def prune_login_attempts(engine: AsyncEngine) -> None:
    """Удаляет устаревшие счётчики, пропуская занятые транзакциями входа строки.

    :param engine: Движок подключения к базе данных.
    """
    expired = (
        select(LoginAttempt.email)
        .where(LoginAttempt.updated_at < func.now() - timedelta(days=1))
        .with_for_update(skip_locked=True)
    )
    async with engine.begin() as connection:
        await connection.execute(delete(LoginAttempt).where(LoginAttempt.email.in_(expired)))


async def expire_login_attempts(engine: AsyncEngine) -> None:
    """Раз в час удаляет устаревшие попытки отдельно от транзакций входа.

    :param engine: Движок подключения к базе данных.
    """
    while True:
        try:
            await prune_login_attempts(engine)
        except (SQLAlchemyError, OSError):
            logging.getLogger(__name__).warning("Не удалось очистить попытки входа", exc_info=True)
        await asyncio.sleep(3600)


class AuthStore:
    """Реализует операции над аккаунтами в сессии PostgreSQL.

    :ivar session: Сессия базы данных для текущей операции.
    """

    def __init__(self, session: AsyncSession) -> None:
        """Принимает сессию БД, которой управляет вызывающая сторона.

        :param session: Сессия базы данных для текущей операции.
        """
        self.session = session

    async def create_user(self, email: str, password: str) -> AccountIdentity:
        """Создаёт аккаунт с ролью пользователя в одной транзакции.

        :param email: Адрес электронной почты.
        :param password: Пароль для проверки учётных данных.
        :returns: Созданная учётная запись.
        :raises AccountAlreadyExists: Учётная запись уже существует.
        """
        password_hash = await asyncio.to_thread(hash_password, password)
        async with self.session.begin():
            user_id = uuid4()
            created = await self.session.scalar(
                insert(User)
                .values(id=user_id, email=normalize_email(email), password_hash=password_hash)
                .on_conflict_do_nothing(index_elements=[User.email])
                .returning(User.id)
            )
            if created is None:
                raise AccountAlreadyExists
            await self.session.execute(insert(UserRole).values(user_id=user_id, role_name="user"))
            return {"id": user_id, "email": normalize_email(email)}

    async def sign_in(
        self,
        email: str,
        password: str,
        old_session: str | None,
    ) -> SignedInAccount | None:
        """Выдаёт сессию в транзакции проверки пароля, не допуская гонки при его смене.

        :param email: Адрес электронной почты.
        :param password: Пароль для проверки учётных данных.
        :param old_session: Прежняя сессия пользователя.
        :returns: Данные пользователя и сессии, если есть, иначе None.
        """
        async with self.session.begin():
            user = await self._authenticate(email, password)
            if user is None:
                return None
            token = await issue_session(self.session, user["id"], old_session)
            return SignedInAccount(user, token)

    async def _authenticate(self, email: str, password: str) -> AccountIdentity | None:
        """Проверяет пароль под блокировкой аккаунта и учитывает попытки входа.

        :param email: Адрес электронной почты.
        :param password: Пароль для проверки учётных данных.
        :returns: Данные учётной записи, если есть, иначе None.
        """
        email = normalize_email(email)
        user = await self.session.scalar(select(User).where(User.email == email).with_for_update())
        now = (await self.session.execute(select(func.now()))).scalar_one()
        attempts = await self.session.get(LoginAttempt, email, with_for_update=True)
        if attempts and attempts.locked_until and attempts.locked_until > now:
            return None
        valid = await asyncio.to_thread(
            verify_password, password, user.password_hash if user else DUMMY_HASH,
        )
        if user and not user.email_confirmed:
            return None
        if not user or not user.active or not valid:
            if attempts is None:
                attempts = LoginAttempt(email=email, failures=1, updated_at=now)
                self.session.add(attempts)
            else:
                recent = attempts.updated_at >= now - timedelta(minutes=15)
                attempts.failures = attempts.failures + 1 if recent else 1
                attempts.locked_until = (
                    now + timedelta(minutes=15) if recent and attempts.failures >= 5 else None
                )
                attempts.updated_at = now
            return None
        if attempts:
            await self.session.delete(attempts)
        return {"id": user.id, "email": user.email}

    async def get_user(self, session: str) -> SessionUser | None:
        """Загружает активного пользователя и его отсортированные роли и разрешения.

        :param session: Идентификатор пользовательской сессии.
        :returns: Пользователь текущей сессии, если есть, иначе None.
        """
        if len(session) > 256:
            return None
        async with self.session.begin():
            rows = (
                await self.session.execute(
                    select(User.id, User.email, UserRole.role_name, RolePermission.permission_name)
                    .join(Session, Session.user_id == User.id)
                    .outerjoin(UserRole, UserRole.user_id == User.id)
                    .outerjoin(RolePermission, RolePermission.role_name == UserRole.role_name)
                    .where(
                        Session.session_hash == session_hash(session),
                        Session.expires_at > func.now(),
                        User.active.is_(True),
                        User.email_confirmed.is_(True)
                        | select(Channel.user_id).where(Channel.user_id == User.id).exists(),
                    ),
                )
            ).all()
            if not rows:
                return None
            return {
                "id": rows[0].id,
                "email": rows[0].email,
                "roles": sorted({row.role_name for row in rows if row.role_name is not None}),
                "permissions": sorted({
                    row.permission_name for row in rows if row.permission_name is not None
                }),
            }

    async def get_profile(self, user_id: UUID) -> AccountProfile | None:
        """Читает имя и контакты, если аккаунт ещё активен.

        :param user_id: Идентификатор пользователя.
        :returns: Профиль пользователя, если есть, иначе None.
        """
        async with self.session.begin():
            row = (
                await self.session.execute(
                    select(
                        User.first_name,
                        User.last_name,
                        User.middle_name,
                        User.phone,
                        User.telegram,
                        User.max_contact,
                    ).where(User.id == user_id, User.active.is_(True)),
                )
            ).one_or_none()
            if row is None:
                return None
            return AccountProfile(
                first_name=row.first_name,
                last_name=row.last_name,
                middle_name=row.middle_name,
                phone=row.phone,
                telegram=row.telegram,
                max_contact=row.max_contact,
            )

    async def save_profile(self, user_id: UUID, profile: AccountProfile) -> AccountProfile | None:
        """Обновляет личные данные активного аккаунта.

        :param user_id: Идентификатор пользователя.
        :param profile: Персональные данные пользователя.
        :returns: Профиль пользователя, если есть, иначе None.
        """
        async with self.session.begin():
            saved_user = await self.session.scalar(
                update(User)
                .where(User.id == user_id, User.active.is_(True))
                .values(
                    first_name=profile.first_name,
                    last_name=profile.last_name,
                    middle_name=profile.middle_name,
                    phone=profile.phone,
                    telegram=profile.telegram,
                    max_contact=profile.max_contact,
                )
                .returning(User.id),
            )
            return profile if saved_user is not None else None

    async def set_role(
        self,
        email: str,
        role: str,
        grant: bool,
    ) -> None:
        """Идемпотентно меняет роль. При неизвестном аккаунте или роли вызывает ValueError.

        :param email: Адрес электронной почты.
        :param role: Роль пользователя.
        :param grant: Предоставлять ли право доступа.
        :raises ValueError: Пользователь или роль не найдены.
        """
        async with self.session.begin():
            user_id = await self.session.scalar(
                select(User.id).where(User.email == normalize_email(email))
            )
            exists = await self.session.scalar(select(Role.name).where(Role.name == role))
            if user_id is None or exists is None:
                raise ValueError("Пользователь или роль не найдены")
            if grant:
                await self.session.execute(
                    insert(UserRole)
                    .values(user_id=user_id, role_name=role)
                    .on_conflict_do_nothing()
                )
            else:
                await self.session.execute(
                    delete(UserRole).where(UserRole.user_id == user_id, UserRole.role_name == role)
                )

    async def delete_session(self, session: str) -> None:
        """Аннулирует сессию. Повторный вызов не меняет состояние.

        :param session: Идентификатор пользовательской сессии.
        """
        async with self.session.begin():
            await self.session.execute(
                delete(Session).where(Session.session_hash == session_hash(session))
            )
