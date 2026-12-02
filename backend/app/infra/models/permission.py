from sqlalchemy import Text
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.models.base import Base


class Permission(Base):
    __tablename__ = "auth_permissions"
    name: Mapped[str] = mapped_column(Text, primary_key=True)
