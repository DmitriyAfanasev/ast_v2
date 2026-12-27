"""Сохраняет результаты поиска по площадкам для истории почтовых заявок."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "a9b136ae7390"
down_revision = "d3a814cf27e9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Добавляет результаты без предположений о количестве старых объявлений."""
    op.add_column("mail_messages", sa.Column("search_results", JSONB()))


def downgrade() -> None:
    """Удаляет результаты, сохраняя прежние статусы поиска."""
    op.drop_column("mail_messages", "search_results")
