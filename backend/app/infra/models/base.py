"""Общая декларативная база для отображений базы данных."""

from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """Служит общей метаданной для ORM-моделей и ревизий Alembic."""
