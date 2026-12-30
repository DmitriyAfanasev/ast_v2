"""Отображение списка исключённых продавцов в PostgreSQL."""

from uuid import UUID

from sqlalchemy import CheckConstraint, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.models.base import Base


class SellerExclusionRow(Base):
    """Хранит название продавца и уникальный ключ сравнения."""

    __tablename__ = "seller_exclusions"
    __table_args__ = (
        CheckConstraint("match_type IN ('exact', 'word_prefix')", name="ck_seller_match_type"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    normalized_name: Mapped[str] = mapped_column(Text, unique=True)
    match_type: Mapped[str] = mapped_column(Text, server_default="exact")
