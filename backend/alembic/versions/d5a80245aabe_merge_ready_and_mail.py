"""Объединяет независимые ветки каталога и сверки почты."""

revision = "d5a80245aabe"
down_revision = ("abe9c6470df1", "dc65ab913d80")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Сохраняет обе схемы без повторного создания объектов."""


def downgrade() -> None:
    """Разделяет ветки без изменения данных."""
