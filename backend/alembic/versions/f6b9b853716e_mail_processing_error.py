"""Store the reason a mail request needs attention.

Revision ID: f6b9b853716e
Revises: d8a4c26b715e
"""

import sqlalchemy as sa
from alembic import op

revision = "f6b9b853716e"
down_revision = "d8a4c26b715e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Добавляет хранение ошибки обработки письма."""
    op.add_column("mail_messages", sa.Column("processing_error", sa.Text(), nullable=True))


def downgrade() -> None:
    """Отменяет добавление ошибки обработки письма."""
    op.drop_column("mail_messages", "processing_error")
