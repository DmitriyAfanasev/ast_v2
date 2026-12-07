from sqlalchemy import ForeignKey
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.models.base import Base


class RolePermission(Base):
    """Связывает роль с выданным ей разрешением."""

    __tablename__ = "auth_role_permissions"
    role_name: Mapped[str] = mapped_column(
        ForeignKey("auth_roles.name", ondelete="CASCADE"), primary_key=True
    )
    permission_name: Mapped[str] = mapped_column(
        ForeignKey("auth_permissions.name", ondelete="CASCADE"), primary_key=True
    )
