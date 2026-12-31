from sqlalchemy import Text
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.models.base import Base


class Permission(Base):
    """Называет разрешение, которое можно выдать роли.

    :cvar __tablename__: Имя таблицы в базе данных.
    :ivar name: Имя разрешения для проверки доступа.
    """

    __tablename__ = "auth_permissions"
    name: Mapped[str] = mapped_column(Text, primary_key=True)
