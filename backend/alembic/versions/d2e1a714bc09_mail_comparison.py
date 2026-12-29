"""Снимок сравнения объявлений в истории заявки."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "d2e1a714bc09"
down_revision = "a89d86c987f1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Добавляет необязательный снимок без изменения старых писем и очередей."""
    op.add_column("mail_messages", sa.Column("comparison", JSONB()))


def downgrade() -> None:
    """Удаляет историю сравнений, оставляя исходные КП и статусы."""
    op.drop_column("mail_messages", "comparison")
