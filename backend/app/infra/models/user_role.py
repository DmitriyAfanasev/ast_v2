from uuid import UUID

from sqlalchemy import ForeignKey
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.models.base import Base


class UserRole(Base):
    """Связывает пользователя с назначенной ролью.

    :cvar __tablename__: Имя таблицы в базе данных.
    :ivar user_id: Идентификатор пользователя.
    :ivar role_name: Имя роли.
    """

    __tablename__ = "auth_user_roles"
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("auth_users.id", ondelete="CASCADE"), primary_key=True
    )
    role_name: Mapped[str] = mapped_column(
        ForeignKey("auth_roles.name", ondelete="CASCADE"), primary_key=True
    )
