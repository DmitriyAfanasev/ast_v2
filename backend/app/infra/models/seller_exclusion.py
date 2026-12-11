"""Отображение списка исключённых продавцов в PostgreSQL."""

from uuid import UUID

from sqlalchemy import Text
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.models.base import Base


class SellerExclusionRow(Base):
    """Хранит название продавца и уникальный ключ сравнения."""

    __tablename__ = "seller_exclusions"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    normalized_name: Mapped[str] = mapped_column(Text, unique=True)
