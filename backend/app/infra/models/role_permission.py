from sqlalchemy import ForeignKey
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.models.base import Base


class RolePermission(Base):
    """Связывает роль с выданным ей разрешением.

    :cvar __tablename__: Имя таблицы в базе данных.
    :ivar role_name: Имя роли.
    :ivar permission_name: Имя разрешения.
    """

    __tablename__ = "auth_role_permissions"
    role_name: Mapped[str] = mapped_column(
        ForeignKey("auth_roles.name", ondelete="CASCADE"), primary_key=True
    )
    permission_name: Mapped[str] = mapped_column(
        ForeignKey("auth_permissions.name", ondelete="CASCADE"), primary_key=True
    )
