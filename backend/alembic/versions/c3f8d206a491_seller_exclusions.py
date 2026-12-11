"""Добавляет список исключённых продавцов."""

import sqlalchemy as sa
from alembic import op

revision = "c3f8d206a491"
down_revision = "b7a3d8e5f901"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Создаёт общий список с уникальными нормализованными названиями."""
    op.create_table(
        "seller_exclusions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("normalized_name", sa.Text(), nullable=False, unique=True),
    )


def downgrade() -> None:
    """Удаляет таблицу вместе с её записями."""
    op.drop_table("seller_exclusions")
