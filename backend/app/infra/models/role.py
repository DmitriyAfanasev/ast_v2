from sqlalchemy import Text
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.models.base import Base


class Role(Base):
    __tablename__ = "auth_roles"
    name: Mapped[str] = mapped_column(Text, primary_key=True)
