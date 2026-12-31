from sqlalchemy import Text
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.models.base import Base


class Role(Base):
    """Называет роль пользователя в системе.

    :cvar __tablename__: Имя таблицы в базе данных.
    :ivar name: Название роли для назначения пользователям.
    """

    __tablename__ = "auth_roles"
    name: Mapped[str] = mapped_column(Text, primary_key=True)
