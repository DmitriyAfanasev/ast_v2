"""Длительность подготовки фотографий для КП по ссылке."""

import sqlalchemy as sa
from alembic import op

revision = "d0ee453f04aa"
down_revision = "b415ca8d7f63"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Оставляет длительность неизвестной для старых заявок."""
    op.add_column("quotes", sa.Column("photo_seconds", sa.Integer(), nullable=True))


def downgrade() -> None:
    """Удаляет длительность подготовки фото."""
    op.drop_column("quotes", "photo_seconds")
