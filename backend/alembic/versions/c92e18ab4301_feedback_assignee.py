"""Закрепление заявки за сотрудником Telegram."""

import sqlalchemy as sa
from alembic import op

revision = "c92e18ab4301"
down_revision = "2a1b3c4d5e6f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Добавляет ответственного и время захвата заявки."""
    op.add_column("mail_feedback", sa.Column("assignee_telegram_id", sa.BigInteger()))
    op.add_column("mail_feedback", sa.Column("assignee_name", sa.Text()))
    op.add_column("mail_feedback", sa.Column("assigned_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    """Удаляет сведения о закреплении заявок."""
    op.drop_column("mail_feedback", "assigned_at")
    op.drop_column("mail_feedback", "assignee_name")
    op.drop_column("mail_feedback", "assignee_telegram_id")
